#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
AI稼働表 (ai_worklog.py)

Claude Code / Codex がローカルに保存しているセッションログを読み込み、
作業ディレクトリ（プロジェクト）ごとに色分けした週カレンダーと集計を表示します。

  ai-worklog.exe                  （ダブルクリック）サーバーモードで起動してブラウザを開く
  python ai_worklog.py            HTMLを生成してブラウザで開く
  python ai_worklog.py --serve    ローカルサーバーで起動（開いたまま1分ごとに自動更新）
  python ai_worklog.py --demo     ダミーデータで見た目を試す
  python ai_worklog.py --help     オプション一覧

読み込むログ
  Claude Code : ~/.claude/projects/**/*.jsonl   （CLAUDE_CONFIG_DIR があればそちら）
  Codex       : ~/.codex/sessions/**/*.jsonl, ~/.codex/archived_sessions/**/*.jsonl （CODEX_HOME があればそちら）
  ※ VS Code 拡張から使った分も同じ場所に保存されます。

設定・キャッシュ : ~/.ai-worklog/ （AI_WORKLOG_HOME で変更可）
  config.json  プロジェクト名・色の指定、パスの統合、除外
  cache.json   解析済みログ。元ログが削除されても履歴として残ります
  colors.json  プロジェクトごとに割り当てた色（毎回同じ色になるよう保存）

依存: Python 3.8 以上の標準ライブラリのみ
"""

import argparse
import json
import os
import random
import re
import sys
import threading
import time
import traceback
import urllib.request
import uuid
import webbrowser
from datetime import datetime, timedelta, timezone
from pathlib import Path

__version__ = "dev"  # リリース時に build.py がタグのバージョンに置き換える

APP_DIR = Path(os.environ.get("AI_WORKLOG_HOME") or (Path.home() / ".ai-worklog"))
CACHE_VERSION = 1
DEFAULT_GAP = 10

# 暗い背景で見分けやすい色（先に登場したプロジェクトから順に割り当て）
PALETTE = [
    "#5B8DEF", "#E5735C", "#4CB782", "#C77DDB", "#E6B34A", "#45B5C4",
    "#E06C9F", "#9AA84B", "#8C8FF0", "#D98A4A", "#5FB8A0", "#B88AA4",
    "#8FB8EE", "#CDB85A", "#6FCBE3", "#B07D62",
]
UNKNOWN_COLOR = "#8B93A7"


# ---------------------------------------------------------------- 時刻・テキスト

_FRAC = re.compile(r"\.(\d+)")


def parse_ts(v):
    """ISO8601文字列（またはエポック秒/ミリ秒）→ エポック秒"""
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return v / 1000.0 if v > 1e11 else float(v)
    if not isinstance(v, str) or len(v) < 10:
        return None
    s = v.strip()
    if s[-1] in "Zz":
        s = s[:-1] + "+00:00"
    m = _FRAC.search(s)
    if m and len(m.group(1)) != 6:  # Python 3.10以前は小数部3/6桁しか読めない
        s = s[:m.start(1)] + (m.group(1) + "000000")[:6] + s[m.end(1):]
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


_TAG_BLOCK = re.compile(r"<([A-Za-z][\w:-]*)(?:\s[^>]*)?>.*?</\1>", re.S)
_WS = re.compile(r"\s+")
_SKIP_PREFIX = ("<", "Caveat:", "[Request interrupted", "# AGENTS.md", "This session is being continued")


def clean_prompt(t):
    """ユーザー入力からタイトル用の1行を作る（システム挿入のタグ類は除く）"""
    if not isinstance(t, str):
        return ""
    t = _TAG_BLOCK.sub(" ", t)
    t = _WS.sub(" ", t).strip()
    if not t or t.startswith(_SKIP_PREFIX):
        return ""
    return t[:140]


def text_of(content):
    if isinstance(content, str):
        return clean_prompt(content)
    if isinstance(content, list):
        for it in content:
            if isinstance(it, dict) and it.get("type") in ("text", "input_text"):
                c = clean_prompt(it.get("text"))
                if c:
                    return c
    return ""


# ---------------------------------------------------------------- ログ解析

def new_rec(tool, sid):
    return {"tool": tool, "sid": sid, "cwd": None, "branch": None,
            "title": None, "tprio": 0, "origin": None, "mins": set()}


def set_title(rec, text, prio):
    if text and prio > rec["tprio"]:
        rec["title"], rec["tprio"] = text, prio


def _lines(path):
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            if not line.strip():
                continue
            try:
                o = json.loads(line)
            except ValueError:
                continue
            if isinstance(o, dict):
                yield o


def scan_claude(path):
    """~/.claude/projects/<dir>/<session>.jsonl（サブエージェントのログも同じsessionIdにまとめる）"""
    recs = {}
    fsid = path.stem
    summary = None
    for o in _lines(path):
        t = o.get("type")
        if t == "summary":
            if summary is None and isinstance(o.get("summary"), str) and o["summary"].strip():
                summary = o["summary"].strip()[:140]
            continue
        sid = o.get("sessionId")
        if not isinstance(sid, str) or not sid:
            sid = fsid
        r = recs.get(sid)
        if r is None:
            r = recs[sid] = new_rec("cl", sid)
        ct = o.get("customTitle")
        if isinstance(ct, str) and ct.strip():
            set_title(r, ct.strip()[:140], 3)
        ts = parse_ts(o.get("timestamp"))
        if ts is not None:
            r["mins"].add(int(ts // 60))
        cwd = o.get("cwd")
        if r["cwd"] is None and isinstance(cwd, str) and cwd:
            r["cwd"] = cwd
        br = o.get("gitBranch")
        if r["branch"] is None and isinstance(br, str) and br and br != "HEAD":
            r["branch"] = br
        if t == "user" and r["tprio"] < 1 and not o.get("isMeta") and not o.get("isSidechain"):
            msg = o.get("message")
            c = text_of(msg.get("content") if isinstance(msg, dict) else msg)
            if c:
                set_title(r, c, 1)
    if summary and recs:
        target = recs.get(fsid) or max(recs.values(), key=lambda x: len(x["mins"]))
        set_title(target, summary, 2)
    return list(recs.values())


_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)


def scan_codex(path):
    """~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl"""
    ids = _UUID.findall(path.name)
    r = new_rec("cx", ids[-1] if ids else path.stem)
    sid_fixed = False
    for o in _lines(path):
        ts = parse_ts(o.get("timestamp"))
        if ts is not None:
            r["mins"].add(int(ts // 60))
        typ = o.get("type")
        p = o.get("payload")
        p = p if isinstance(p, dict) else {}
        if typ == "session_meta":
            if not sid_fixed and isinstance(p.get("id"), str) and p["id"]:
                r["sid"], sid_fixed = p["id"], True
            if r["cwd"] is None and isinstance(p.get("cwd"), str) and p["cwd"]:
                r["cwd"] = p["cwd"]
            g = p.get("git") if isinstance(p.get("git"), dict) else {}
            if r["branch"] is None and isinstance(g.get("branch"), str) and g["branch"]:
                r["branch"] = g["branch"]
            if r["origin"] is None:
                orig = str(p.get("originator") or "").lower()
                src = p.get("source") if isinstance(p.get("source"), str) else ""
                if "vscode" in orig or "vscode" in src.lower():
                    r["origin"] = "VS Code"
                elif src:
                    r["origin"] = src
            pts = parse_ts(p.get("timestamp"))
            if pts is not None:
                r["mins"].add(int(pts // 60))
        elif typ == "turn_context":
            if r["cwd"] is None and isinstance(p.get("cwd"), str) and p["cwd"]:
                r["cwd"] = p["cwd"]
        elif typ == "event_msg":
            if p.get("type") == "user_message" and r["tprio"] < 1:
                set_title(r, clean_prompt(p.get("message")), 1)
        elif typ == "response_item":
            if p.get("type") == "message" and p.get("role") == "user" and r["tprio"] < 0.5:
                set_title(r, text_of(p.get("content")), 0.5)
        elif typ is None and "instructions" in o and isinstance(o.get("id"), str) and not sid_fixed:
            r["sid"], sid_fixed = o["id"], True  # 旧形式のヘッダ行
    return [r]


def _ser(r):
    d = dict(r)
    d["mins"] = sorted(r["mins"])
    return d


class Scanner:
    """ファイルごとの解析結果をキャッシュ。元ファイルが消えても結果は残す（Claude Codeは古いログを自動削除するため）"""

    def __init__(self, use_cache=True, rebuild=False):
        self.path = APP_DIR / "cache.json"
        self.use_cache = use_cache
        self.entries = {}
        self.dirty = False
        if use_cache and not rebuild:
            try:
                with open(self.path, "r", encoding="utf-8") as f:
                    raw = json.load(f)
                if raw.get("v") == CACHE_VERSION:
                    self.entries = raw.get("files", {})
            except (OSError, ValueError):
                pass

    def scan(self, roots):
        sources = []
        for tool, root in roots:
            count = 0
            if root.is_dir():
                for p in root.rglob("*.jsonl"):
                    try:
                        st = p.stat()
                    except OSError:
                        continue
                    count += 1
                    k = str(p)
                    e = self.entries.get(k)
                    if e and e.get("m") == st.st_mtime_ns and e.get("s") == st.st_size:
                        continue
                    try:
                        recs = scan_claude(p) if tool == "cl" else scan_codex(p)
                    except OSError:
                        continue
                    self.entries[k] = {"t": tool, "m": st.st_mtime_ns, "s": st.st_size,
                                       "r": [_ser(r) for r in recs if r["mins"]]}
                    self.dirty = True
            sources.append({"tool": tool, "path": str(root), "files": count, "exists": root.is_dir()})
        self.save()
        records = [r for e in self.entries.values() for r in e.get("r", [])]
        return records, sources

    def save(self):
        if not (self.use_cache and self.dirty):
            return
        try:
            APP_DIR.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"v": CACHE_VERSION, "files": self.entries}, f, ensure_ascii=False, separators=(",", ":"))
            os.replace(tmp, self.path)
            self.dirty = False
        except OSError as ex:
            print(f"[警告] キャッシュを保存できませんでした: {ex}", file=sys.stderr)


def merge_sessions(records):
    """同じセッションIDの記録を1つにまとめる（再開・サブエージェント・複数ファイル）"""
    out = {}
    for r in records:
        mins = r.get("mins") or []
        if not mins:
            continue
        first = mins[0]
        k = (r["tool"], r["sid"])
        s = out.get(k)
        if s is None:
            s = out[k] = dict(r, mins=set(mins), first=first)
            continue
        s["mins"].update(mins)
        earlier = first < s["first"]
        for f in ("cwd", "branch", "origin"):
            if r.get(f) and (not s.get(f) or earlier):
                s[f] = r[f]
        if r.get("title") and (r["tprio"] > s["tprio"] or (r["tprio"] == s["tprio"] and earlier)):
            s["title"], s["tprio"] = r["title"], r["tprio"]
        s["first"] = min(s["first"], first)
    return list(out.values())


def to_intervals(mins, gap):
    ms = sorted(mins)
    out = []
    a = b = ms[0]
    for m in ms[1:]:
        if m - b <= gap:
            b = m
        else:
            out.append([a, b + 1])
            a = b = m
    out.append([a, b + 1])
    return out


# ---------------------------------------------------------------- プロジェクト判定

def norm_path(p):
    s = str(p).strip().replace("\\", "/")
    if s.startswith("~"):
        s = str(Path.home()).replace("\\", "/") + s[1:]
    while len(s) > 1 and s.endswith("/") and not re.match(r"^[A-Za-z]:/$", s):
        s = s[:-1]
    if re.match(r"^[A-Za-z]:", s):
        s = s[0].upper() + s[1:]
    return s


def path_key(s):
    if re.match(r"^[A-Za-z]:", s) or s.startswith("//") or sys.platform in ("win32", "darwin"):
        return s.lower()
    return s


def basename(s):
    parts = [x for x in s.split("/") if x]
    return parts[-1] if parts else s


def _under(k, pref):
    return k == pref or k.startswith(pref.rstrip("/") + "/")


def load_config(path):
    if not path.exists():
        return {}
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            cfg = json.load(f)
        return cfg if isinstance(cfg, dict) else {}
    except (OSError, ValueError) as ex:
        print(f"[警告] 設定ファイルを読めませんでした（{path}）: {ex}", file=sys.stderr)
        return {}


CONFIG_TEMPLATE = {
    "_説明": "projects: match（パスの前方一致）に当てはまるセッションを1つのプロジェクトにまとめ、名前と色を指定します。"
             "ignore: 当てはまるパスを集計から外します。gap_minutes: ログがこの分数以上途切れたら別ブロックにします。",
    "gap_minutes": DEFAULT_GAP,
    "projects": [],
    "ignore": [],
    "_例_projects": [
        {"match": "C:/Users/you/dev/my-app", "name": "My App", "color": "#5B8DEF"},
        {"match": "~/dev/monorepo", "name": "Monorepo（配下のフォルダもまとめる）"},
    ],
}


def build_projects(sessions, cfg, persist_colors=True):
    home_key = path_key(norm_path(Path.home()))
    rules = []
    for pr in cfg.get("projects") or []:
        if isinstance(pr, dict) and pr.get("match"):
            n = norm_path(pr["match"])
            rules.append((path_key(n), n, pr.get("name"), pr.get("color")))
    rules.sort(key=lambda x: -len(x[0]))
    ignores = [path_key(norm_path(x)) for x in (cfg.get("ignore") or []) if isinstance(x, str) and x]

    projs = {}
    kept = []
    for s in sessions:
        cwd = s.get("cwd")
        if not cwd:
            key, path, name, color = "?", "", "（ディレクトリ不明）", UNKNOWN_COLOR
        else:
            n = norm_path(cwd)
            # Claude Code の worktree（<repo>/.claude/worktrees/<name>）や <repo>/.worktrees/<name> は元リポジトリに統合
            n = re.sub(r"/\.(?:claude/)?worktrees/[^/]+(?:/.*)?$", "", n)
            k = path_key(n)
            if any(_under(k, i) for i in ignores):
                continue
            rule = next((r for r in rules if _under(k, r[0])), None)
            wt = re.search(r"/\.codex/worktrees/[^/]+/([^/]+)", n)
            if rule:
                key, path, name, color = rule[0], rule[1], rule[2] or basename(rule[1]), rule[3]
            elif wt:  # Codex の worktree は後で同名リポジトリに寄せる
                key, path, name, color = "wt:" + wt.group(1).lower(), n, wt.group(1), None
            elif k == home_key:
                key, path, name, color = k, n, "~（ホーム）", None
            else:
                key, path, name, color = k, n, basename(n), None
        pj = projs.get(key)
        if pj is None:
            pj = projs[key] = {"k": key, "path": path, "n": name, "c": color, "first": s["first"], "custom": bool(color) or key in [r[0] for r in rules]}
        pj["first"] = min(pj["first"], s["first"])
        if cwd:
            pj.setdefault("names", set()).add(basename(n).lower())
        s["pkey"] = key
        kept.append(s)

    # Codex worktree → 同じフォルダ名のプロジェクトが1つだけならそこへ統合
    for key in [k for k in projs if k.startswith("wt:")]:
        name = key[3:]
        cands = [p for p in projs.values() if not p["k"].startswith("wt:") and name in p.get("names", ())]
        if len(cands) == 1:
            tgt = cands[0]
            tgt["first"] = min(tgt["first"], projs[key]["first"])
            for s in kept:
                if s["pkey"] == key:
                    s["pkey"] = tgt["k"]
            del projs[key]

    # 同名フォルダが複数あるときは親フォルダ名も付ける
    by_name = {}
    for p in projs.values():
        by_name.setdefault(p["n"], []).append(p)
    for name, ps in by_name.items():
        if len(ps) > 1:
            for p in ps:
                if not p["custom"] and p["path"]:
                    parts = [x for x in p["path"].split("/") if x]
                    p["n"] = "/".join(parts[-2:]) if len(parts) >= 2 else p["n"]

    # 色：保存済みの割り当てを優先し、新しいプロジェクトには未使用の色を順に
    color_file = APP_DIR / "colors.json"
    saved = {}
    if persist_colors:
        try:
            with open(color_file, "r", encoding="utf-8") as f:
                saved = json.load(f) or {}
        except (OSError, ValueError):
            saved = {}
    used = set(saved.values())
    order = sorted(projs.values(), key=lambda p: p["first"])
    extra = 0
    changed = False
    for p in order:
        if p["c"]:
            continue
        if p["k"] in saved:
            p["c"] = saved[p["k"]]
            continue
        free = [c for c in PALETTE if c not in used]
        if free:
            c = free[0]
        else:
            hue = (len(saved) * 137.508 + extra * 47) % 360
            extra += 1
            c = f"hsl({hue:.0f},55%,62%)"
        p["c"] = c
        saved[p["k"]] = c
        used.add(c)
        changed = True
    if persist_colors and changed:
        try:
            APP_DIR.mkdir(parents=True, exist_ok=True)
            with open(color_file, "w", encoding="utf-8") as f:
                json.dump(saved, f, ensure_ascii=False, indent=1)
        except OSError:
            pass
    return order, kept


# ---------------------------------------------------------------- データ組み立て

def assemble(sessions, cfg, gap, sources, demo=False, persist_colors=True):
    projects, kept = build_projects(sessions, cfg, persist_colors=persist_colors)
    idx = {p["k"]: i for i, p in enumerate(projects)}
    kept.sort(key=lambda s: s["first"])
    out_s = []
    for s in kept:
        out_s.append({
            "t": s["tool"], "id": s["sid"], "p": idx[s["pkey"]],
            "ti": s.get("title") or "", "br": s.get("branch") or "", "o": s.get("origin") or "",
            "cwd": s.get("cwd") or "", "iv": to_intervals(s["mins"], gap),
        })
    return {
        "v": 1, "version": __version__, "generated": int(time.time() * 1000), "gap": gap, "demo": demo, "sources": sources,
        "projects": [{"k": p["k"], "n": p["n"], "path": p["path"], "c": p["c"]} for p in projects],
        "sessions": out_s,
    }


def default_roots(args):
    roots = []
    cdirs = args.claude_dir or [os.environ.get("CLAUDE_CONFIG_DIR") or str(Path.home() / ".claude")]
    for d in cdirs:
        p = Path(os.path.expanduser(d))
        roots.append(("cl", p / "projects" if ((p / "projects").is_dir() or not p.is_dir()) else p))
    xdirs = args.codex_dir or [os.environ.get("CODEX_HOME") or str(Path.home() / ".codex")]
    for d in xdirs:
        p = Path(os.path.expanduser(d))
        if (p / "sessions").is_dir() or (p / "archived_sessions").is_dir() or not args.codex_dir:
            roots.append(("cx", p / "sessions"))
            if (p / "archived_sessions").is_dir():
                roots.append(("cx", p / "archived_sessions"))
        else:
            roots.append(("cx", p))
    return roots


def config_path(args):
    return Path(os.path.expanduser(args.config)) if args.config else APP_DIR / "config.json"


def ensure_config_template(args):
    if args.config:
        return
    p = APP_DIR / "config.json"
    if p.exists():
        return
    try:
        APP_DIR.mkdir(parents=True, exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            json.dump(CONFIG_TEMPLATE, f, ensure_ascii=False, indent=2)
    except OSError:
        pass


def build_data(args, scanner):
    cfg = load_config(config_path(args))
    gap = args.gap or int(cfg.get("gap_minutes") or DEFAULT_GAP)
    records, sources = scanner.scan(default_roots(args))
    return assemble(merge_sessions(records), cfg, gap, sources)


def demo_data(gap=DEFAULT_GAP):
    rnd = random.Random(7)
    names = [("web-app", 30), ("api-server", 22), ("infra-scripts", 14), ("chrome-ext", 11),
             ("game-client", 12), ("data-pipeline", 7), ("docs-site", 5)]
    titles = ["ログイン画面のバリデーションを直して", "READMEを最新の手順に更新", "APIレスポンスをキャッシュしたい",
              "テストが落ちる原因を調べて", "Terraformのplan差分を確認", "設定画面のUIを整える", "CIのビルド時間を短縮",
              "エラーハンドリングを見直す", "型エラーをすべて解消", "リリースノートを作成", "N+1クエリを解消",
              "ドラッグ&ドロップの不具合修正", "ログ出力を構造化する", "依存パッケージを更新"]
    branches = ["main", "feature/cache", "fix/login", "chore/deps", "feature/settings-ui"]
    pop, wts = zip(*names)
    now = time.time()
    today = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    recs = []
    for d in range(-27, 1):
        day = today + timedelta(days=d)
        weekend = day.weekday() >= 5
        for _ in range(rnd.randint(3, 6) if weekend else rnd.randint(7, 13)):
            if rnd.random() < 0.07:  # 寝ている間の長時間タスク
                h, dur = rnd.uniform(0, 2.5), rnd.randint(120, 300)
            else:
                h = rnd.choice([9, 10, 10, 11, 13, 14, 14, 15, 16, 17, 18, 21, 22, 23] if not weekend
                               else [10, 11, 13, 14, 15, 16, 21, 22, 23]) + rnd.random()
                dur = int(rnd.choice([10, 18, 25, 35, 50, 70, 95, 130]) * rnd.uniform(0.7, 1.3))
            start = int((day + timedelta(hours=h)).timestamp() // 60)
            mins, m = set(), start
            while m < start + dur:
                burst = rnd.randint(3, 25)
                mins.update(x for x in range(m, min(m + burst, start + dur)) if rnd.random() < 0.8)
                m += burst + (rnd.randint(12, 40) if rnd.random() < 0.12 else rnd.randint(0, 4))
            mins = sorted(x for x in mins if x * 60 <= now)
            if not mins:
                continue
            name = rnd.choices(pop, weights=wts)[0]
            recs.append({"tool": "cl" if rnd.random() < 0.6 else "cx",
                         "sid": str(uuid.UUID(int=rnd.getrandbits(128), version=4)),
                         "cwd": f"C:\\Users\\you\\dev\\{name}", "branch": rnd.choice(branches),
                         "title": rnd.choice(titles), "tprio": 1, "origin": "VS Code", "mins": mins})
    return assemble(merge_sessions(recs), {}, gap, [], demo=True, persist_colors=False)


def render_html(data, live=False):
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c")
    return HTML.replace("/*__LIVE__*/false", "true" if live else "false", 1).replace("/*__DATA__*/null", payload, 1)


# ---------------------------------------------------------------- 起動

def _is_running(port):
    """そのポートで動いているのがAI稼働表かどうか"""
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(f"http://127.0.0.1:{port}/data.json", timeout=2) as r:
            d = json.loads(r.read().decode("utf-8"))
        return isinstance(d, dict) and "sessions" in d and "projects" in d
    except Exception:
        return False


def serve(args):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    scanner = Scanner(use_cache=not args.demo, rebuild=args.rebuild)
    lock = threading.Lock()

    def data():
        with lock:
            return demo_data(args.gap or DEFAULT_GAP) if args.demo else build_data(args, scanner)

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            path = self.path.split("?", 1)[0]
            if path in ("/", "/index.html"):
                body, ctype = render_html(data(), live=True).encode("utf-8"), "text/html; charset=utf-8"
            elif path == "/data.json":
                body, ctype = json.dumps(data(), ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8"
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    class Server(ThreadingHTTPServer):
        # WindowsではSO_REUSEADDRを付けると使用中のポートにも重ねてbindできてしまうため外す
        allow_reuse_address = os.name != "nt"
        daemon_threads = True

    srv = None
    for port in range(args.port, args.port + 20):
        try:
            srv = Server(("127.0.0.1", port), Handler)
            break
        except OSError:
            if _is_running(port):  # 既に起動中ならそれを開くだけ
                url = f"http://127.0.0.1:{port}/"
                print(f"すでに起動しています: {url}", flush=True)
                if not args.no_open:
                    webbrowser.open(url)
                if getattr(sys, "frozen", False):
                    time.sleep(2)
                return
    if srv is None:
        raise SystemExit(f"ポート {args.port}〜{args.port + 19} がすべて使用中です。--port で別の番号を指定してください")
    url = f"http://127.0.0.1:{port}/"
    print(f"AI稼働表 {__version__} を起動しました: {url}", flush=True)
    print("ブラウザを閉じても動き続けます。終了するにはこのウィンドウで Ctrl+C を押すか、ウィンドウを閉じてください", flush=True)
    if not args.no_open:
        webbrowser.open(url)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("終了しました")


def main():
    try:
        sys.stdout.reconfigure(errors="replace")
        sys.stderr.reconfigure(errors="replace")
    except (AttributeError, ValueError):
        pass
    ap = argparse.ArgumentParser(description="Claude Code / Codex の稼働をプロジェクト別に週カレンダー表示します")
    ap.add_argument("--serve", action="store_true", help="ローカルサーバーで起動（開いたまま1分ごとに自動更新）")
    ap.add_argument("--port", type=int, default=8765, help="--serve 時のポート（既定: 8765）")
    ap.add_argument("--out", help="出力HTMLのパス（既定: ~/.ai-worklog/index.html）")
    ap.add_argument("--no-open", action="store_true", help="ブラウザを自動で開かない")
    ap.add_argument("--gap", type=int, help="ログがこの分数以上途切れたら別ブロックにする（既定: 10）")
    ap.add_argument("--claude-dir", action="append", default=[], metavar="DIR",
                    help="Claude Codeのディレクトリ（~/.claude）。複数指定可。WSLなら \\\\wsl$\\Ubuntu\\home\\<user>\\.claude など")
    ap.add_argument("--codex-dir", action="append", default=[], metavar="DIR", help="Codexのディレクトリ（~/.codex）。複数指定可")
    ap.add_argument("--config", help="設定ファイル（既定: ~/.ai-worklog/config.json）")
    ap.add_argument("--rebuild", action="store_true", help="キャッシュを作り直す（削除済みログの履歴も消えます）")
    ap.add_argument("--demo", action="store_true", help="ダミーデータで表示を試す")
    ap.add_argument("--version", action="version", version=f"ai-worklog {__version__}")
    args = ap.parse_args()

    # exeをダブルクリックしたとき（引数なし）はサーバーモードで起動
    if getattr(sys, "frozen", False) and len(sys.argv) == 1:
        args.serve = True

    if args.serve:
        if not args.demo:
            ensure_config_template(args)
        serve(args)
        return

    t0 = time.time()
    if args.demo:
        data = demo_data(args.gap or DEFAULT_GAP)
    else:
        ensure_config_template(args)
        data = build_data(args, Scanner(rebuild=args.rebuild))
        for s in data["sources"]:
            label = "Claude Code" if s["tool"] == "cl" else "Codex"
            state = f"{s['files']} ファイル" if s["exists"] else "見つかりません"
            print(f"  {label:<11} {s['path']}  … {state}")
    out = Path(os.path.expanduser(args.out)) if args.out else APP_DIR / "index.html"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(render_html(data), encoding="utf-8")
    print(f"セッション {len(data['sessions'])} 件 / プロジェクト {len(data['projects'])} 件（{time.time() - t0:.1f}秒）")
    print(f"出力: {out}")
    if not args.no_open:
        webbrowser.open(out.resolve().as_uri())


# ---------------------------------------------------------------- 画面（HTML/CSS/JS）

HTML = r"""<!DOCTYPE html>
<html lang="ja">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>AI稼働表</title>
<style>
:root{--bg:#0f1115;--panel:#171a21;--panel2:#1f232c;--line:#2a303c;--line2:#1d212a;--text:#e6e8ee;--muted:#8b93a7;--accent:#86a8ff;--now:#ff5a5a}
*{box-sizing:border-box}
html,body{margin:0;height:100%;background:var(--bg);color:var(--text);font:13px/1.45 -apple-system,BlinkMacSystemFont,"Segoe UI","Hiragino Sans","Noto Sans JP","Yu Gothic UI",Meiryo,sans-serif}
body{display:flex;flex-direction:column;overflow:hidden}
button,select,input{font:inherit;color:inherit}
button{background:var(--panel2);border:1px solid var(--line);border-radius:7px;padding:5px 10px;cursor:pointer;white-space:nowrap}
button:hover{border-color:#414a5c}
button:disabled{opacity:.35;cursor:default}
button.on{background:#2a3b6b;border-color:#4d68b8}
header{display:flex;align-items:center;gap:6px;padding:9px 12px;background:var(--panel);border-bottom:1px solid var(--line);flex-wrap:wrap}
.brand{font-weight:800;letter-spacing:.02em;margin-right:6px}
.badge{font-size:11px;padding:1px 7px;border-radius:99px;background:#3b2f14;color:#f0c46a;border:1px solid #5a4720}
.badge.live{background:#13301f;color:#6fd69a;border-color:#245236}
#range{font-weight:700;font-size:14px;margin-left:4px}
.spacer{flex:1}
.seg{display:inline-flex}
.seg button{border-radius:0}
.seg button:first-child{border-radius:7px 0 0 7px}
.seg button:last-child{border-radius:0 7px 7px 0}
.seg button+button{margin-left:-1px}
#legend{display:flex;gap:6px;padding:7px 12px;overflow-x:auto;border-bottom:1px solid var(--line);align-items:center;min-height:38px}
.chip{display:inline-flex;align-items:center;gap:6px;padding:3px 10px;border-radius:99px;background:var(--panel2);border:1px solid var(--line);white-space:nowrap;cursor:pointer;font-size:12px;user-select:none}
.chip.off{opacity:.35}
.chip b{font-weight:700}
.dot{width:10px;height:10px;border-radius:3px;flex:none;display:inline-block}
.hint{color:var(--muted);font-size:11.5px;white-space:nowrap}
.sw{display:inline-block;width:18px;height:10px;border-radius:2px;vertical-align:-1px;background:#8a93a8 repeating-linear-gradient(135deg,rgba(255,255,255,.4) 0 3px,transparent 3px 7px)}
main{flex:1;overflow:auto;position:relative}
/* カレンダー */
.cal{min-width:100%;width:max-content}
.cal-head,.cal-body{display:grid;grid-template-columns:50px repeat(var(--n),minmax(var(--colmin),1fr))}
.cal-head{position:sticky;top:0;z-index:8;background:var(--bg);border-bottom:1px solid var(--line)}
.corner{position:sticky;left:0;background:var(--bg);z-index:2}
.dh{padding:6px 7px 6px;border-left:1px solid var(--line2);cursor:pointer;min-width:0}
.dh:hover{background:#151821}
.dh .wd{font-size:11px;color:var(--muted)}
.dh .dt{font-size:17px;font-weight:800;line-height:1.2}
.dh.sun .wd,.dh.sun .dt{color:#ff8080}
.dh.sat .wd,.dh.sat .dt{color:#7fb0ff}
.dh.today .dt{display:inline-block;background:var(--accent);color:#0b0d12;border-radius:6px;padding:0 5px}
.dh .hrs{font-size:11px;color:var(--muted);margin-top:1px}
.mix{display:flex;height:4px;border-radius:2px;overflow:hidden;margin-top:4px;background:var(--line2)}
.mix i{display:block;height:100%}
.axis{position:sticky;left:0;z-index:5;background:var(--bg);height:calc(var(--hour)*24)}
.axis div{position:absolute;right:7px;transform:translateY(-50%);font-size:10px;color:var(--muted)}
.col{position:relative;height:calc(var(--hour)*24);border-left:1px solid var(--line2);background-image:linear-gradient(to bottom,var(--line2) 1px,transparent 1px);background-size:100% var(--hour)}
.blk{position:absolute;border-radius:4px;background:var(--c);color:#0b0d12;font-size:10.5px;line-height:13px;padding:1px 4px;overflow:hidden;cursor:pointer;box-shadow:inset 0 0 0 1px rgba(0,0,0,.28);white-space:nowrap}
.blk.cx{background-image:repeating-linear-gradient(135deg,rgba(255,255,255,.28) 0 3px,transparent 3px 7px)}
.blk:hover{filter:brightness(1.15);z-index:3}
.blk.sel{outline:2px solid #fff;outline-offset:0;z-index:4}
.blk .tg{font-weight:800;opacity:.65;margin-right:3px}
.blk .nm,.blk .ti{display:block;overflow:hidden;text-overflow:ellipsis}
.blk .nm{font-weight:700}
.blk .ti{opacity:.8}
.now{position:absolute;left:-1px;right:0;height:2px;background:var(--now);z-index:6;pointer-events:none}
.now:before{content:"";position:absolute;left:-4px;top:-3px;width:8px;height:8px;border-radius:50%;background:var(--now)}
.empty{padding:40px 20px;color:var(--muted);text-align:center;line-height:1.9}
.empty code{background:var(--panel2);padding:1px 6px;border-radius:5px}
/* 集計 */
.sum{padding:14px 16px 40px;max-width:1100px;margin:0 auto}
.sum .bar-top{display:flex;align-items:center;gap:10px;margin-bottom:12px;flex-wrap:wrap}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(160px,1fr));gap:10px;margin-bottom:14px}
.card{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:11px 14px}
.card .k{font-size:11.5px;color:var(--muted)}
.card .v{font-size:22px;font-weight:800;margin-top:2px}
.card .s{font-size:11.5px;color:var(--muted)}
.box{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:12px 14px;margin-bottom:14px}
.box h3{margin:0 0 8px;font-size:13px}
svg text{fill:var(--muted);font-size:10px}
svg .tot{fill:var(--text);font-weight:700}
.tw{overflow-x:auto}
table{width:100%;border-collapse:collapse;font-size:12.5px}
th{color:var(--muted);font-weight:600;text-align:right;padding:6px 8px;border-bottom:1px solid var(--line);white-space:nowrap}
th:first-child,td:first-child{text-align:left}
td{padding:7px 8px;border-bottom:1px solid var(--line2);text-align:right;white-space:nowrap;vertical-align:middle}
td .pth{color:var(--muted);font-size:11px;max-width:320px;overflow:hidden;text-overflow:ellipsis}
td.pbar{min-width:170px;text-align:left}
td.pbar .track{height:8px;border-radius:4px;background:var(--line2);overflow:hidden;margin-bottom:3px}
td.pbar .track i{display:block;height:100%}
td .sub{color:var(--muted);font-size:11px}
tr.off{opacity:.35}
tr[data-k]{cursor:pointer}
.note{color:var(--muted);font-size:11.5px;line-height:1.8;margin:6px 2px}
/* パネル */
.panel{position:fixed;z-index:30;background:var(--panel);border:1px solid var(--line);border-radius:12px;box-shadow:0 14px 50px rgba(0,0,0,.55)}
#sheet{right:16px;bottom:16px;width:min(440px,calc(100vw - 24px));padding:14px 16px}
#filter{right:12px;top:58px;width:min(380px,calc(100vw - 24px));max-height:calc(100vh - 80px);overflow:auto;padding:12px 14px}
.panel[hidden]{display:none}
.ph{display:flex;align-items:center;gap:8px;margin-bottom:8px}
.ph b{font-size:14px}
.ph .x{margin-left:auto;padding:2px 9px}
.tool{font-size:11px;color:var(--muted);border:1px solid var(--line);border-radius:99px;padding:0 7px}
.sh-ti{font-size:13.5px;margin:2px 0 10px;line-height:1.5}
dl{display:grid;grid-template-columns:auto 1fr;gap:5px 12px;margin:0;font-size:12px}
dt{color:var(--muted)}
dd{margin:0;min-width:0;word-break:break-all}
.cmd{display:flex;gap:6px;align-items:center}
.cmd code{background:#0c0e12;border:1px solid var(--line);border-radius:6px;padding:3px 7px;font-size:11px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;flex:1;min-width:0}
.cmd button{padding:2px 8px;font-size:11.5px}
.acts{display:flex;gap:6px;margin-top:12px;flex-wrap:wrap}
.fl label{display:flex;align-items:center;gap:7px;padding:4px 2px;cursor:pointer}
.fl .grp{border-top:1px solid var(--line2);padding-top:8px;margin-top:8px}
.fl .grp>.t{font-size:11.5px;color:var(--muted);margin-bottom:3px;display:flex;align-items:center;gap:6px}
.fl .grp>.t button{padding:1px 8px;font-size:11px}
.fl input[type=search]{width:100%;background:#0c0e12;border:1px solid var(--line);border-radius:7px;padding:6px 9px}
.fl select{background:var(--panel2);border:1px solid var(--line);border-radius:6px;padding:3px 6px}
.pi .pn{flex:1;min-width:0}
.pi .pn small{display:block;color:var(--muted);font-size:10.5px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.pi .pt{color:var(--muted);font-size:11.5px}
.meta{color:var(--muted);font-size:11px;margin-top:10px;line-height:1.7;word-break:break-all}
@media (max-width:640px){
  header{gap:5px;padding:8px}
  .brand{display:none}
  #range{font-size:13px}
  #filter{top:96px}
}
</style>
</head>
<body>
<header>
  <span class="brand">AI稼働表</span>
  <button data-act="prev" title="前へ（←）">◀</button><button data-act="next" title="次へ（→）">▶</button>
  <button data-act="today" title="今日（T）">今日</button>
  <span id="range"></span><span id="stamp"></span>
  <span class="spacer"></span>
  <span class="seg"><button data-view="week" title="W">週</button><button data-view="day" title="D">日</button><button data-view="sum" title="S">集計</button></span>
  <button data-act="filter">絞り込み</button>
</header>
<div id="legend"></div>
<main id="main"></main>
<div id="sheet" class="panel" hidden></div>
<div id="filter" class="panel fl" hidden></div>
<script>
(() => {
'use strict';
let DATA = /*__DATA__*/null;
const LIVE = /*__LIVE__*/false;
const MIN = 60000, HOUR = 3600000;
const WD = ['日','月','火','水','木','金','土'];
const $ = s => document.querySelector(s);
const main = $('#main'), sheet = $('#sheet'), filt = $('#filter');
const esc = s => String(s == null ? '' : s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const store = {
  get(k, d){ try { const v = localStorage.getItem('aiwl.' + k); return v == null ? d : JSON.parse(v); } catch (e) { return d; } },
  set(k, v){ try { localStorage.setItem('aiwl.' + k, JSON.stringify(v)); } catch (e) {} }
};

// ---- 日付
const sod = d => new Date(d.getFullYear(), d.getMonth(), d.getDate());
const addD = (d, n) => new Date(d.getFullYear(), d.getMonth(), d.getDate() + n);
const som = d => new Date(d.getFullYear(), d.getMonth(), 1);
const addM = (d, n) => new Date(d.getFullYear(), d.getMonth() + n, 1);
const pad = n => String(n).padStart(2, '0');
const hm = t => { const d = new Date(t); return pad(d.getHours()) + ':' + pad(d.getMinutes()); };
const md = d => (d.getMonth() + 1) + '/' + d.getDate();
const ymd = d => d.getFullYear() + '/' + md(d);
const fmtH = ms => (ms / HOUR).toFixed(1) + 'h';
const fmtHM = ms => { const m = Math.round(ms / MIN); return m < 60 ? m + '分' : Math.floor(m / 60) + '時間' + (m % 60 ? (m % 60) + '分' : ''); };

// ---- 状態
const st = {
  view: store.get('view', 'week'),
  period: store.get('period', 'week'),
  anchor: sod(new Date()),
  hidden: new Set(store.get('hidden', [])),
  tools: Object.assign({cl: true, cx: true}, store.get('tools', {})),
  q: '',
  ws: store.get('ws', 1),
  hour: 42,
  sel: -1,
};
if (!['week','day','sum'].includes(st.view)) st.view = 'week';
const sow = d => addD(sod(d), -((d.getDay() - st.ws + 7) % 7));
const save = () => { store.set('view', st.view); store.set('period', st.period); store.set('hidden', [...st.hidden]); store.set('tools', st.tools); store.set('ws', st.ws); };

// ---- データ
let P = [], S = [];
function load(d){
  DATA = d;
  P = d.projects.map((p, i) => Object.assign({}, p, {i}));
  S = d.sessions.map((s, i) => {
    const ivs = s.iv.map(([a, b]) => [a * MIN, b * MIN]);
    return Object.assign({}, s, {i, ivs, proj: P[s.p], total: ivs.reduce((t, [a, b]) => t + b - a, 0), first: ivs[0][0], last: ivs[ivs.length - 1][1]});
  });
}
const matchQ = s => {
  if (!st.q) return true;
  const q = st.q.toLowerCase();
  return [s.ti, s.proj.n, s.proj.path, s.br, s.cwd].some(x => (x || '').toLowerCase().includes(q));
};
const baseVisible = () => S.filter(s => st.tools[s.t] && matchQ(s));
const visible = () => baseVisible().filter(s => !st.hidden.has(s.proj.k));

// ---- 計算
function merge(iv){
  if (iv.length < 2) return iv.map(x => x.slice());
  const a = iv.slice().sort((x, y) => x[0] - y[0]);
  const out = [a[0].slice()];
  for (let i = 1; i < a.length; i++) {
    const L = out[out.length - 1];
    if (a[i][0] <= L[1]) L[1] = Math.max(L[1], a[i][1]); else out.push(a[i].slice());
  }
  return out;
}
const total = iv => iv.reduce((t, [u, v]) => t + v - u, 0);

// 同時に複数プロジェクトが動いていた時間は等分して配分（合計＝稼働時間）
function allocate(byProj){
  const ev = [];
  for (const [p, list] of byProj) for (const [a, b] of list) { ev.push([a, 1, p]); ev.push([b, -1, p]); }
  ev.sort((x, y) => x[0] - y[0] || x[1] - y[1]);
  const active = new Map(), res = new Map();
  let last = null, wall = 0;
  for (const [t, d, p] of ev) {
    if (last !== null && active.size && t > last) {
      const dt = (t - last) / active.size;
      for (const q of active.keys()) res.set(q, (res.get(q) || 0) + dt);
      wall += t - last;
    }
    if (d > 0) active.set(p, (active.get(p) || 0) + 1);
    else { const c = active.get(p) - 1; if (c > 0) active.set(p, c); else active.delete(p); }
    last = t;
  }
  return {alloc: res, wall};
}

function stats(a, b, sessions){
  const per = new Map(), all = [];
  let n = 0;
  for (const s of sessions) {
    if (s.last <= a || s.first >= b) continue;
    let e = null;
    for (const [x, y] of s.ivs) {
      if (y <= a) continue;
      if (x >= b) break;
      const u = Math.max(x, a), v = Math.min(y, b);
      if (!e) {
        e = per.get(s.p);
        if (!e) { e = {iv: [], agent: 0, cl: 0, cx: 0, n: 0, real: 0, alloc: 0}; per.set(s.p, e); }
        e.n++; n++;
      }
      e.iv.push([u, v]); e.agent += v - u; e[s.t] += v - u; all.push([u, v]);
    }
  }
  const byProj = new Map();
  for (const [p, e] of per) { e.iv = merge(e.iv); e.real = total(e.iv); byProj.set(p, e.iv); }
  const {alloc, wall} = allocate(byProj);
  let agent = 0, cl = 0, cx = 0;
  for (const [p, e] of per) { e.alloc = alloc.get(p) || 0; agent += e.agent; cl += e.cl; cx += e.cx; }
  const ev = [];
  for (const [u, v] of all) { ev.push([u, 1]); ev.push([v, -1]); }
  ev.sort((x, y) => x[0] - y[0] || x[1] - y[1]);
  let c = 0, peak = 0;
  for (const [, d] of ev) { c += d; if (c > peak) peak = c; }
  return {per, wall, agent, cl, cx, n, peak};
}
const ranked = per => [...per.entries()].sort((x, y) => y[1].alloc - x[1].alloc || y[1].real - x[1].real);

// ---- 表示範囲
function range(){
  if (st.view === 'day') return [st.anchor, addD(st.anchor, 1)];
  if (st.view === 'week' || st.period === 'week') { const a = sow(st.anchor); return [a, addD(a, 7)]; }
  if (st.period === 'month') { const a = som(st.anchor); return [a, addM(a, 1)]; }
  if (!S.length) return [st.anchor, addD(st.anchor, 1)];
  let a = Infinity, b = -Infinity;
  for (const s of S) { a = Math.min(a, s.first); b = Math.max(b, s.last); }
  return [sod(new Date(a)), addD(sod(new Date(b - 1)), 1)];
}
function rangeLabel(A, B){
  const end = addD(B, -1);
  if (st.view === 'day') return `${ymd(A)}（${WD[A.getDay()]}）`;
  if (st.view === 'sum' && st.period === 'month') return `${A.getFullYear()}年${A.getMonth() + 1}月`;
  if (st.view === 'sum' && st.period === 'all') return `全期間 ${ymd(A)} – ${ymd(end)}`;
  return `${ymd(A)} – ${A.getFullYear() === end.getFullYear() ? md(end) : ymd(end)}`;
}

// ---- 凡例
function renderLegend(a, b){
  const t = stats(a, b, baseVisible());
  const items = ranked(t.per);
  let h = items.map(([p, e]) => {
    const pj = P[p];
    return `<span class="chip${st.hidden.has(pj.k) ? ' off' : ''}" data-k="${esc(pj.k)}" title="${esc(pj.path || pj.n)}（クリックで表示切替）"><span class="dot" style="background:${pj.c}"></span>${esc(pj.n)} <b>${fmtH(e.real)}</b></span>`;
  }).join('');
  if (!items.length) h = '<span class="hint">この期間の記録はありません</span>';
  h += `<span class="hint" style="margin-left:6px"><span class="sw"></span> 斜線＝Codex</span>`;
  $('#legend').innerHTML = h;
}

// ---- カレンダー
function layout(segs, H){
  const minDur = 4 / H * HOUR;
  segs.sort((x, y) => x.u - y.u || (y.v - y.u) - (x.v - x.u));
  let cluster = [], lanes = [], end = -Infinity;
  const flush = () => { for (const g of cluster) g.cols = lanes.length; cluster = []; lanes = []; };
  for (const g of segs) {
    const ve = Math.max(g.v, g.u + minDur);
    if (cluster.length && g.u >= end) flush();
    let li = lanes.findIndex(e => e <= g.u);
    if (li < 0) { li = lanes.length; lanes.push(ve); } else lanes[li] = ve;
    g.lane = li; cluster.push(g); end = Math.max(end, ve);
  }
  if (cluster.length) flush();
}

function renderCal(days){
  const vis = visible(), H = st.hour, now = Date.now(), today = +sod(new Date());
  let head = '<div class="corner"></div>', cols = '';
  for (const d of days) {
    const a = +d, b = +addD(d, 1), dow = d.getDay();
    const t = stats(a, b, vis);
    const mix = ranked(t.per).map(([p, e]) => `<i style="flex:${e.alloc};background:${P[p].c}" title="${esc(P[p].n)} ${fmtH(e.alloc)}"></i>`).join('');
    head += `<div class="dh${a === today ? ' today' : ''}${dow === 0 ? ' sun' : dow === 6 ? ' sat' : ''}" data-day="${a}" title="${st.view === 'week' ? 'この日を開く' : '週表示に戻る'}">
      <div class="wd">${WD[dow]}</div><div class="dt">${md(d)}</div><div class="hrs">${t.wall ? fmtH(t.wall) + (t.peak > 1 ? ` · 最大${t.peak}並列` : '') : '–'}</div><div class="mix">${mix}</div></div>`;
    const segs = [];
    for (const s of vis) {
      if (s.last <= a || s.first >= b) continue;
      for (const [x, y] of s.ivs) { const u = Math.max(x, a), v = Math.min(y, b); if (u < v) segs.push({s, u, v}); }
    }
    layout(segs, H);
    let blocks = '';
    for (const g of segs) {
      const top = (g.u - a) / HOUR * H, h = Math.max((g.v - g.u) / HOUR * H, 3);
      const w = 100 / g.cols, s = g.s;
      const tip = `${s.proj.n}｜${s.t === 'cl' ? 'Claude' : 'Codex'}｜${hm(g.u)}–${hm(g.v)}（${fmtHM(g.v - g.u)}）${s.ti ? '\n' + s.ti : ''}`;
      blocks += `<div class="blk ${s.t}${s.i === st.sel ? ' sel' : ''}" data-s="${s.i}" data-u="${g.u}" data-v="${g.v}" style="top:${top.toFixed(1)}px;height:${h.toFixed(1)}px;left:calc(${(g.lane * w).toFixed(3)}% + 1px);width:calc(${w.toFixed(3)}% - 2px);--c:${s.proj.c}" title="${esc(tip)}">`
        + (h >= 14 ? `<span class="tg">${s.t}</span>${hm(g.u)}` : '')
        + (h >= 28 ? `<span class="nm">${esc(s.proj.n)}</span>` : '')
        + (h >= 44 && s.ti ? `<span class="ti">${esc(s.ti)}</span>` : '') + '</div>';
    }
    if (now >= a && now < b) blocks += `<div class="now" style="top:${((now - a) / HOUR * H).toFixed(1)}px"></div>`;
    cols += `<div class="col">${blocks}</div>`;
  }
  let axis = '';
  for (let h = 1; h < 24; h++) axis += `<div style="top:${h * H}px">${pad(h)}:00</div>`;
  main.innerHTML = `<div class="cal" style="--n:${days.length};--colmin:${days.length > 1 ? '84px' : '0px'};--hour:${H}px">
    <div class="cal-head">${head}</div><div class="cal-body"><div class="axis">${axis}</div>${cols}</div></div>`;
}

// ---- 集計
function niceStep(maxH){
  for (const s of [0.5, 1, 2, 3, 4, 6, 8, 12, 24, 48, 100, 200, 500, 1000]) if (maxH / s <= 5) return s;
  return 2000;
}
function renderSum(A, B){
  const a = +A, b = +B, vis = visible();
  const T = stats(a, b, vis);
  const order = ranked(T.per).map(([p]) => p);
  const buckets = [];
  if (st.period === 'all') {
    for (let m = som(A); +m < b; m = addM(m, 1)) buckets.push({a: Math.max(+m, a), b: Math.min(+addM(m, 1), b), lab: `${String(m.getFullYear()).slice(2)}/${m.getMonth() + 1}`});
  } else {
    for (let d = A; +d < b; d = addD(d, 1)) buckets.push({a: +d, b: +addD(d, 1), lab: st.period === 'week' ? md(d) + (main.clientWidth >= 560 ? `(${WD[d.getDay()]})` : '') : String(d.getDate()), dow: d.getDay()});
  }
  const sub = vis.filter(s => s.last > a && s.first < b);
  for (const k of buckets) k.t = stats(k.a, k.b, sub);

  // 積み上げ棒グラフ
  const W = Math.max(320, Math.min(1068, main.clientWidth - 62)), Hc = 210, L = 36, Bm = 22, Tm = 16;
  const maxH = Math.max(0.5, ...buckets.map(k => k.t.wall / HOUR));
  const step = niceStep(maxH), top = Math.ceil(maxH / step) * step;
  const y = h => Tm + (Hc - Tm - Bm) * (1 - h / top);
  const bw = (W - L) / Math.max(1, buckets.length);
  let svg = '';
  for (let v = 0; v <= top + 1e-9; v += step) svg += `<line x1="${L}" x2="${W}" y1="${y(v)}" y2="${y(v)}" stroke="#262b36"/><text x="${L - 5}" y="${y(v) + 3}" text-anchor="end">${+v.toFixed(1)}h</text>`;
  buckets.forEach((k, i) => {
    const x = L + i * bw + bw * 0.16, w = Math.max(2, bw * 0.68);
    let acc = 0;
    for (const p of order) {
      const e = k.t.per.get(p); if (!e || !e.alloc) continue;
      const h0 = acc / HOUR, h1 = (acc + e.alloc) / HOUR; acc += e.alloc;
      svg += `<rect x="${x.toFixed(1)}" y="${y(h1).toFixed(1)}" width="${w.toFixed(1)}" height="${Math.max(0, y(h0) - y(h1)).toFixed(1)}" fill="${P[p].c}"><title>${esc(P[p].n)} ${fmtH(e.alloc)}</title></rect>`;
    }
    if (k.t.wall && bw >= 18) svg += `<text class="tot" x="${(x + w / 2).toFixed(1)}" y="${(y(k.t.wall / HOUR) - 4).toFixed(1)}" text-anchor="middle">${(k.t.wall / HOUR).toFixed(1)}</text>`;
    const showLab = buckets.length <= 16 || i % 2 === 0 || i === buckets.length - 1;
    if (showLab) svg += `<text x="${(L + i * bw + bw / 2).toFixed(1)}" y="${Hc - 6}" text-anchor="middle"${k.dow === 0 ? ' style="fill:#ff8080"' : k.dow === 6 ? ' style="fill:#7fb0ff"' : ''}>${esc(k.lab)}</text>`;
  });

  // 表（非表示中のプロジェクトも薄く出す）
  const Tall = stats(a, b, baseVisible());
  const rows = ranked(Tall.per).map(([p, e]) => {
    const pj = P[p], off = st.hidden.has(pj.k), alloc = off ? 0 : (T.per.get(p) || {}).alloc || 0;
    const pct = T.wall ? alloc / T.wall * 100 : 0;
    return `<tr data-k="${esc(pj.k)}" class="${off ? 'off' : ''}" title="クリックで表示切替">
      <td><span class="dot" style="background:${pj.c}"></span> <b>${esc(pj.n)}</b><div class="pth">${esc(pj.path)}</div></td>
      <td class="pbar"><div class="track"><i style="width:${pct.toFixed(1)}%;background:${pj.c}"></i></div>${off ? '非表示' : `${fmtH(alloc)}（${pct.toFixed(0)}%）`}</td>
      <td>${fmtH(e.real)}</td>
      <td>${fmtH(e.agent)}<div class="sub">cl ${fmtH(e.cl)} / cx ${fmtH(e.cx)}</div></td>
      <td>${e.n}</td></tr>`;
  }).join('');

  const par = T.wall ? (T.agent / T.wall).toFixed(1) : '0';
  main.innerHTML = `<div class="sum">
    <div class="bar-top"><span class="seg"><button data-period="week" class="${st.period === 'week' ? 'on' : ''}">週</button><button data-period="month" class="${st.period === 'month' ? 'on' : ''}">月</button><button data-period="all" class="${st.period === 'all' ? 'on' : ''}">全期間</button></span></div>
    <div class="cards">
      <div class="card"><div class="k">稼働時間</div><div class="v">${fmtH(T.wall)}</div><div class="s">どれかのAIが動いていた時間</div></div>
      <div class="card"><div class="k">延べエージェント時間</div><div class="v">${fmtH(T.agent)}</div><div class="s">平均 ${par} 並列 · 最大 ${T.peak} 並列</div></div>
      <div class="card"><div class="k">Claude / Codex</div><div class="v">${fmtH(T.cl)} <span style="font-size:14px;color:var(--muted)">/</span> ${fmtH(T.cx)}</div><div class="s">延べ時間の内訳</div></div>
      <div class="card"><div class="k">セッション</div><div class="v">${T.n}</div><div class="s">${T.per.size} プロジェクト</div></div>
    </div>
    <div class="box"><h3>${st.period === 'all' ? '月別' : '日別'}の時間配分（プロジェクト別）</h3><svg viewBox="0 0 ${W} ${Hc}" width="100%" style="max-width:${W}px;display:block">${svg}</svg></div>
    <div class="box"><h3>プロジェクト別</h3><div class="tw"><table>
      <thead><tr><th>プロジェクト</th><th style="text-align:left">配分時間</th><th>実時間</th><th>延べ（Claude / Codex）</th><th>セッション</th></tr></thead>
      <tbody>${rows || '<tr><td colspan="5" class="hint">この期間の記録はありません</td></tr>'}</tbody></table></div>
      <p class="note">配分時間：複数プロジェクトが同時に動いていた時間は等分して振り分け。合計が稼働時間と一致するので「どこにどれだけ時間を割いたか」の比較向け<br>
      実時間：そのプロジェクトで何かしらのセッションが動いていた時間 ／ 延べ：セッションごとの時間の合計（並列分は重複して数える）<br>
      ログが ${DATA.gap} 分以上途切れたところで区切っています（--gap で変更可）</p></div></div>`;
}

// ---- 詳細
function showDetail(si, u, v){
  const s = S[si]; if (!s) return;
  st.sel = si;
  document.querySelectorAll('.blk.sel').forEach(x => x.classList.remove('sel'));
  document.querySelectorAll(`.blk[data-s="${si}"]`).forEach(x => x.classList.add('sel'));
  const p = s.proj;
  const cmd = s.t === 'cl' ? `claude --resume ${s.id}` : `codex resume ${s.id}`;
  sheet.innerHTML = `<div class="ph"><span class="dot" style="background:${p.c}"></span><b>${esc(p.n)}</b>
      <span class="tool">${s.t === 'cl' ? 'Claude Code' : 'Codex'}${s.o ? ' · ' + esc(s.o) : ''}</span><button class="x" data-act="close-sheet">×</button></div>
    ${s.ti ? `<div class="sh-ti">${esc(s.ti)}</div>` : ''}
    <dl>
      <dt>このブロック</dt><dd>${ymd(new Date(u))} ${hm(u)}–${hm(v)}（${fmtHM(v - u)}）</dd>
      <dt>セッション計</dt><dd>${fmtHM(s.total)}（${md(new Date(s.first))} ${hm(s.first)} 〜 ${md(new Date(s.last))} ${hm(s.last)}）</dd>
      ${s.br ? `<dt>ブランチ</dt><dd>${esc(s.br)}</dd>` : ''}
      <dt>フォルダ</dt><dd class="cmd"><code title="${esc(s.cwd)}">${esc(s.cwd || '不明')}</code>${s.cwd ? `<button data-copy="${esc(s.cwd)}">コピー</button>` : ''}</dd>
      <dt>再開</dt><dd class="cmd"><code title="${esc(cmd)}">${esc(cmd)}</code><button data-copy="${esc(cmd)}">コピー</button></dd>
    </dl>
    <div class="acts"><button data-act="only" data-k="${esc(p.k)}">このプロジェクトだけ表示</button><button data-act="hide" data-k="${esc(p.k)}">このプロジェクトを隠す</button></div>`;
  sheet.hidden = false;
}
function closeSheet(){ sheet.hidden = true; st.sel = -1; document.querySelectorAll('.blk.sel').forEach(x => x.classList.remove('sel')); }

async function copy(text, btn){
  try { await navigator.clipboard.writeText(text); }
  catch (e) {
    const ta = document.createElement('textarea'); ta.value = text; document.body.appendChild(ta); ta.select();
    try { document.execCommand('copy'); } catch (_) {}
    ta.remove();
  }
  const o = btn.textContent; btn.textContent = 'コピー済み'; setTimeout(() => { btn.textContent = o; }, 1200);
}

// ---- 絞り込み
function renderFilter(){
  const per = new Map();
  for (const s of S) {
    const e = per.get(s.p) || {t: 0, last: 0};
    e.t += s.total; e.last = Math.max(e.last, s.last); per.set(s.p, e);
  }
  const list = [...per.entries()].sort((x, y) => y[1].last - x[1].last).map(([p, e]) => {
    const pj = P[p];
    return `<label class="pi"><input type="checkbox" data-pk="${esc(pj.k)}" ${st.hidden.has(pj.k) ? '' : 'checked'}><span class="dot" style="background:${pj.c}"></span>
      <span class="pn">${esc(pj.n)}<small>${esc(pj.path)}</small></span><span class="pt">${fmtH(e.t)}</span></label>`;
  }).join('');
  const src = (DATA.sources || []).map(s => `${s.tool === 'cl' ? 'Claude Code' : 'Codex'}: ${esc(s.path)}（${s.exists ? s.files + 'ファイル' : '見つかりません'}）`).join('<br>');
  filt.innerHTML = `<div class="ph"><b>絞り込み</b><button class="x" data-act="close-filter">×</button></div>
    <input type="search" id="q" placeholder="タイトル・パス・ブランチで検索" value="${esc(st.q)}">
    <div class="grp"><div class="t">ツール</div>
      <label><input type="checkbox" data-tool="cl" ${st.tools.cl ? 'checked' : ''}> Claude Code</label>
      <label><input type="checkbox" data-tool="cx" ${st.tools.cx ? 'checked' : ''}> Codex <span class="sw"></span></label></div>
    <div class="grp"><div class="t">プロジェクト（最近使った順・延べ時間）<button data-act="all">全部</button><button data-act="none">なし</button></div>${list || '<div class="hint">なし</div>'}</div>
    <div class="grp"><div class="t">表示</div><label>週の始まり <select id="ws"><option value="1" ${st.ws === 1 ? 'selected' : ''}>月曜</option><option value="0" ${st.ws === 0 ? 'selected' : ''}>日曜</option></select></label></div>
    <div class="meta">ai-worklog ${esc(DATA.version || '')} · 作成 ${ymd(new Date(DATA.generated))} ${hm(DATA.generated)}${LIVE ? '（1分ごとに自動更新）' : '（最新にするにはスクリプトを再実行）'}<br>区切り：${DATA.gap}分以上ログがない所<br>${src}</div>`;
}

// ---- 全体
function scrollTarget(a, b){
  const H = st.hour, now = Date.now();
  let y = 7 * H;
  if (now >= a && now < b) {
    const ny = (now - sod(new Date(now))) / HOUR * H;
    if (ny < y || ny > y + main.clientHeight - 80) y = ny - main.clientHeight / 2;
  }
  return Math.max(0, y);
}
function render(resetScroll){
  if (!DATA) return;
  const [A, B] = range();
  $('#range').textContent = rangeLabel(A, B);
  $('#stamp').innerHTML = DATA.demo ? '<span class="badge">デモデータ</span>' : LIVE ? '<span class="badge live">● ライブ</span>' : '';
  document.querySelectorAll('[data-view]').forEach(x => x.classList.toggle('on', x.dataset.view === st.view));
  const noNav = st.view === 'sum' && st.period === 'all';
  document.querySelectorAll('[data-act=prev],[data-act=next]').forEach(x => { x.disabled = noNav; });
  renderLegend(+A, +B);
  if (!S.length) {
    const src = (DATA.sources || []).map(s => `<code>${esc(s.path)}</code>（${s.exists ? s.files + 'ファイル' : '見つかりません'}）`).join('<br>');
    main.innerHTML = `<div class="empty">ログが見つかりませんでした。<br>${src}<br>別の場所にある場合は <code>--claude-dir</code> / <code>--codex-dir</code> で指定してください。</div>`;
  } else if (st.view === 'sum') {
    const keep = main.scrollTop;
    renderSum(A, B);
    main.scrollTop = resetScroll ? 0 : keep;
  } else {
    const keepY = main.scrollTop, keepX = main.scrollLeft;
    renderCal(st.view === 'day' ? [A] : Array.from({length: 7}, (_, i) => addD(A, i)));
    if (resetScroll) { main.scrollTop = scrollTarget(+A, +B); main.scrollLeft = 0; } else { main.scrollTop = keepY; main.scrollLeft = keepX; }
  }
  save();
}
function nav(dir){
  if (st.view === 'day') st.anchor = addD(st.anchor, dir);
  else if (st.view === 'week' || st.period === 'week') st.anchor = addD(st.anchor, 7 * dir);
  else if (st.period === 'month') st.anchor = addM(st.anchor, dir);
  render(true);
}
function setView(v){ st.view = v; render(true); }
function toggle(k){ if (st.hidden.has(k)) st.hidden.delete(k); else st.hidden.add(k); render(false); if (!filt.hidden) renderFilter(); }

document.addEventListener('click', e => {
  const t = e.target;
  const blk = t.closest('.blk');
  if (blk) { showDetail(+blk.dataset.s, +blk.dataset.u, +blk.dataset.v); return; }
  const dh = t.closest('.dh[data-day]');
  if (dh) { if (st.view === 'week') { st.anchor = new Date(+dh.dataset.day); setView('day'); } else setView('week'); return; }
  const chip = t.closest('.chip[data-k]');
  if (chip) { toggle(chip.dataset.k); return; }
  const row = t.closest('tr[data-k]');
  if (row) { toggle(row.dataset.k); return; }
  const vb = t.closest('[data-view]');
  if (vb) { setView(vb.dataset.view); return; }
  const pb = t.closest('[data-period]');
  if (pb) { st.period = pb.dataset.period; render(true); return; }
  const cp = t.closest('[data-copy]');
  if (cp) { copy(cp.dataset.copy, cp); return; }
  const ab = t.closest('[data-act]');
  if (!ab) return;
  switch (ab.dataset.act) {
    case 'prev': nav(-1); break;
    case 'next': nav(1); break;
    case 'today': st.anchor = sod(new Date()); render(true); break;
    case 'filter': if (filt.hidden) { renderFilter(); filt.hidden = false; } else filt.hidden = true; break;
    case 'close-filter': filt.hidden = true; break;
    case 'close-sheet': closeSheet(); break;
    case 'all': st.hidden.clear(); render(false); renderFilter(); break;
    case 'none': P.forEach(p => st.hidden.add(p.k)); render(false); renderFilter(); break;
    case 'only': st.hidden = new Set(P.filter(p => p.k !== ab.dataset.k).map(p => p.k)); render(false); if (!filt.hidden) renderFilter(); break;
    case 'hide': st.hidden.add(ab.dataset.k); closeSheet(); render(false); if (!filt.hidden) renderFilter(); break;
  }
});
document.addEventListener('change', e => {
  const t = e.target;
  if (t.dataset.tool) { st.tools[t.dataset.tool] = t.checked; render(false); }
  else if (t.dataset.pk) { if (t.checked) st.hidden.delete(t.dataset.pk); else st.hidden.add(t.dataset.pk); render(false); }
  else if (t.id === 'ws') { st.ws = +t.value; render(true); }
});
document.addEventListener('input', e => { if (e.target.id === 'q') { st.q = e.target.value.trim(); render(false); } });
document.addEventListener('keydown', e => {
  if (e.target.matches('input,select,textarea')) { if (e.key === 'Escape') e.target.blur(); return; }
  if (e.metaKey || e.ctrlKey || e.altKey) return;
  const k = e.key;
  if (k === 'ArrowLeft') nav(-1);
  else if (k === 'ArrowRight') nav(1);
  else if (k === 't' || k === 'T') { st.anchor = sod(new Date()); render(true); }
  else if (k === 'w' || k === 'W') setView('week');
  else if (k === 'd' || k === 'D') setView('day');
  else if (k === 's' || k === 'S') setView('sum');
  else if (k === 'Escape') { closeSheet(); filt.hidden = true; }
});
let rt = 0;
window.addEventListener('resize', () => { clearTimeout(rt); rt = setTimeout(() => { if (st.view === 'sum') render(false); }, 150); });

load(DATA);
render(true);
setInterval(async () => {
  if (LIVE) {
    try { const r = await fetch('data.json', {cache: 'no-store'}); if (r.ok) load(await r.json()); } catch (e) {}
  }
  render(false);
}, 60000);
})();
</script>
</body>
</html>
"""

def run():
    try:
        main()
    except KeyboardInterrupt:
        pass
    except Exception:
        traceback.print_exc()
        if getattr(sys, "frozen", False):  # exeの窓がすぐ閉じてエラーが読めない事態を防ぐ
            try:
                input("\nエラーが発生しました。Enterキーで閉じます…")
            except (EOFError, KeyboardInterrupt):
                pass
        sys.exit(1)


if __name__ == "__main__":
    run()
