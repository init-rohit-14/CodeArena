"""CodeArena: a small online code judge. Submitted code runs inside a locked-down Docker container."""
import os
import secrets
import sqlite3
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import closing
from datetime import datetime, timedelta

from flask import Flask, abort, jsonify, redirect, render_template_string, request, session
from werkzeug.security import check_password_hash, generate_password_hash

app = Flask(__name__)
DB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "codearena.db")
TIME_LIMIT = 2  # seconds
DIFFICULTIES = ("Easy", "Medium", "Hard")
TIME_FORMAT = "%Y-%m-%d %H:%M:%S"  # contest and submission times, server's local time
WRONG_PENALTY = 5  # minutes added for each wrong attempt before a problem is solved

# image: Docker image, file: name the code is saved as, compile: runs first, run: runs for each test
LANGUAGES = {
    "python": {"name": "Python", "image": "python:3.13-slim", "file": "solution.py", "compile": None,
               "run": "python solution.py", "limit": TIME_LIMIT},
    "c": {"name": "C", "image": "gcc:15", "file": "solution.c",
          "compile": "gcc solution.c -o solution.out -lm", "run": "./solution.out", "limit": TIME_LIMIT},
    "cpp": {"name": "C++", "image": "gcc:15", "file": "solution.cpp",
            "compile": "g++ solution.cpp -o solution.out", "run": "./solution.out", "limit": TIME_LIMIT},
    # the Java JVM takes time to start, so it gets a higher limit
    "java": {"name": "Java", "image": "eclipse-temurin:25-jdk", "file": "Main.java",
             "compile": "javac -encoding utf-8 Main.java", "run": "java -cp . Main", "limit": TIME_LIMIT * 2},
}

# Secret key that signs the login cookie, created on first run
KEY_FILE = os.path.join(os.path.dirname(DB), "secret.key")
if not os.path.exists(KEY_FILE):
    with open(KEY_FILE, "w") as f:
        f.write(secrets.token_hex(32))
with open(KEY_FILE) as f:
    app.secret_key = f.read()
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"

# New problem: (title, statement, [(input, output), ...])
PROBLEMS = [
    ("Sum of Two Numbers", "You are given two integers on one line. Print their sum.",
     [("2 3\n", "5"), ("10 -4\n", "6"), ("0 0\n", "0")]),
    ("Even or Odd", "You are given an integer. Print Even if it is even, otherwise print Odd.",
     [("4\n", "Even"), ("7\n", "Odd"), ("0\n", "Even"), ("-3\n", "Odd")]),
    ("Reverse a String", "You are given a word. Print it reversed.",
     [("hello\n", "olleh"), ("a\n", "a"), ("CodeArena\n", "anerAedoC")]),
    ("Factorial", "You are given an integer n (0 to 20). Print the factorial of n.",
     [("5\n", "120"), ("0\n", "1"), ("10\n", "3628800"), ("20\n", "2432902008176640000")]),
    ("Largest of Three Numbers", "You are given three integers on one line. Print the largest one.",
     [("2 3 5\n", "5"), ("-1 0 8\n", "8"), ("100 52 99\n", "100"), ("-7 -2 -9\n", "-2")]),
]


def query(sql, args=()):
    with closing(sqlite3.connect(DB)) as con, con:
        con.row_factory = sqlite3.Row
        return con.execute(sql, args).fetchall()


def init_db():
    query("CREATE TABLE IF NOT EXISTS problems (id INTEGER PRIMARY KEY, title TEXT UNIQUE, statement TEXT)")
    query("CREATE TABLE IF NOT EXISTS testcases (id INTEGER PRIMARY KEY, problem_id INTEGER, input TEXT, output TEXT)")
    query("CREATE TABLE IF NOT EXISTS submissions (id INTEGER PRIMARY KEY, problem_id INTEGER, "
          "code TEXT, verdict TEXT, time TEXT DEFAULT (datetime('now', 'localtime')))")
    query("CREATE TABLE IF NOT EXISTS users (id INTEGER PRIMARY KEY, username TEXT UNIQUE, password TEXT)")
    # Older databases do not have the user_id column
    if "user_id" not in [c["name"] for c in query("PRAGMA table_info(submissions)")]:
        query("ALTER TABLE submissions ADD COLUMN user_id INTEGER")
    if "language" not in [c["name"] for c in query("PRAGMA table_info(submissions)")]:
        query("ALTER TABLE submissions ADD COLUMN language TEXT DEFAULT 'python'")
    if "is_admin" not in [c["name"] for c in query("PRAGMA table_info(users)")]:
        query("ALTER TABLE users ADD COLUMN is_admin INTEGER DEFAULT 0")
    if "difficulty" not in [c["name"] for c in query("PRAGMA table_info(problems)")]:
        query("ALTER TABLE problems ADD COLUMN difficulty TEXT DEFAULT 'Easy'")
    # "Clear" only hides a submission from the history lists
    if "hidden" not in [c["name"] for c in query("PRAGMA table_info(submissions)")]:
        query("ALTER TABLE submissions ADD COLUMN hidden INTEGER DEFAULT 0")
    query("CREATE TABLE IF NOT EXISTS contests (id INTEGER PRIMARY KEY, title TEXT, start TEXT, end TEXT)")
    query("CREATE TABLE IF NOT EXISTS contest_problems (contest_id INTEGER, problem_id INTEGER, "
          "PRIMARY KEY (contest_id, problem_id))")
    if "contest_id" not in [c["name"] for c in query("PRAGMA table_info(submissions)")]:
        query("ALTER TABLE submissions ADD COLUMN contest_id INTEGER")
    # starter problems are added only to an empty database, later ones come from the admin panel
    if not query("SELECT 1 FROM problems LIMIT 1"):
        for title, statement, tests in PROBLEMS:
            add_problem(title, statement, tests)


def add_problem(title, statement, tests, difficulty="Easy"):
    # one transaction: a problem is never saved without its test cases
    with closing(sqlite3.connect(DB)) as con, con:
        pid = con.execute("INSERT INTO problems (title, statement, difficulty) VALUES (?, ?, ?)",
                          (title, statement, difficulty)).lastrowid
        con.executemany("INSERT INTO testcases (problem_id, input, output) VALUES (?, ?, ?)",
                        [(pid, i, o) for i, o in tests])


def update_problem(pid, title, statement, tests, difficulty):
    # same id, so submissions stay linked; test cases are replaced in the same transaction
    with closing(sqlite3.connect(DB)) as con, con:
        con.execute("UPDATE problems SET title = ?, statement = ?, difficulty = ? WHERE id = ?",
                    (title, statement, difficulty, pid))
        con.execute("DELETE FROM testcases WHERE problem_id = ?", (pid,))
        con.executemany("INSERT INTO testcases (problem_id, input, output) VALUES (?, ?, ?)",
                        [(pid, i, o) for i, o in tests])


def now():
    return datetime.now().strftime(TIME_FORMAT)


def seconds_until(moment):
    return max(0, int((datetime.strptime(moment, TIME_FORMAT) - datetime.now()).total_seconds()) + 1)


def contest_of(pid):
    """The running or next contest that contains this problem, or None."""
    rows = query("SELECT c.* FROM contests c JOIN contest_problems cp ON cp.contest_id = c.id "
                 "WHERE cp.problem_id = ? AND c.end > ? ORDER BY c.start LIMIT 1", (pid, now()))
    return rows[0] if rows else None


def check_not_locked(pid):
    # problems of a contest that has not started are secret
    contest = contest_of(pid)
    if contest and contest["start"] > now() and not is_admin():
        abort(404)
    return contest


def is_admin():
    return bool(query("SELECT 1 FROM users WHERE id = ? AND is_admin = 1", (session.get("user_id"),)))


STYLE = """<!doctype html>
<html lang="en">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>CodeArena</title>
<link rel="icon" type="image/png" href="/static/favicon.png">
<style>
  :root { --bg:#0b0e14; --card:#131722; --soft:#1a1f2d; --line:#252b3b; --text:#e6e9f0; --dim:#8c95ab;
          --accent:#6366f1; --good:#34d399; --bad:#f87171; --warn:#fbbf24; }
  * { box-sizing:border-box; }
  body { margin:0; min-height:100vh; display:flex; flex-direction:column; background:var(--bg);
         color:var(--text); font:14.5px/1.6 Inter, "Segoe UI", system-ui, sans-serif; }
  a { color:var(--text); text-decoration:none; }
  nav { position:sticky; top:0; z-index:20; display:flex; flex-wrap:wrap; gap:6px; align-items:center;
        padding:10px 28px; background:var(--card); border-bottom:1px solid var(--line); }
  .logo { display:flex; gap:10px; align-items:center; font-size:18px; font-weight:700; margin-right:28px; }
  .mark { background:linear-gradient(135deg,#6366f1,#a855f7); color:#fff; border-radius:8px; padding:2px 8px;
          font:700 14px/24px monospace; }
  .link { padding:6px 14px; border-radius:8px; color:var(--dim); font-weight:500; }
  .link:hover, .link.active { background:var(--soft); color:var(--text); }
  .user { margin-left:auto; display:flex; gap:12px; align-items:center; }
  .avatar { display:inline-grid; place-items:center; width:30px; height:30px; border-radius:50%;
            background:var(--accent); color:#fff; font-weight:700; text-transform:uppercase; }
  main { width:100%; max-width:1000px; margin:0 auto; padding:28px 16px; flex:1; }
  main.wide { max-width:1440px; }
  footer { text-align:center; color:var(--dim); font-size:13px; padding:16px; border-top:1px solid var(--line); }
  h1 { font-size:26px; margin:0; } h3, h4 { margin:0 0 12px; }
  .card { background:var(--card); border:1px solid var(--line); border-radius:14px; padding:20px 24px;
          margin-bottom:18px; overflow-x:auto; }
  .head { margin-bottom:22px; }
  .stats { display:grid; grid-template-columns:repeat(auto-fit,minmax(180px,1fr)); gap:16px; margin-bottom:18px; }
  .stats .card { margin:0; } .stats b { display:block; font-size:28px; }
  .bar { height:6px; background:var(--soft); border-radius:6px; overflow:hidden; margin-top:8px; }
  .bar div { height:100%; background:var(--good); }
  table { width:100%; border-collapse:collapse; }
  th, td { text-align:left; padding:12px 10px; border-bottom:1px solid var(--line); }
  th { color:var(--dim); font-size:12px; font-weight:600; text-transform:uppercase; letter-spacing:.05em; }
  tbody tr:hover, .hover tr:hover td { background:var(--soft); }
  tr:last-child td { border-bottom:0; }
  .badge { display:inline-block; padding:2px 12px; border-radius:20px; font-size:12.5px; font-weight:600;
           background:var(--soft); color:var(--dim); }
  .badge.ok { background:rgba(52,211,153,.14); color:var(--good); }
  input, select, textarea { background:var(--bg); color:var(--text); border:1px solid var(--line);
                            border-radius:8px; padding:9px 12px; font:inherit; }
  input:focus, select:focus, textarea:focus { outline:2px solid var(--accent); border-color:transparent; }
  textarea { width:100%; font:14px monospace; }
  button { background:var(--accent); color:#fff; border:0; border-radius:8px; padding:9px 22px;
           font:inherit; font-weight:600; cursor:pointer; }
  button:hover { filter:brightness(1.12); } button:disabled { opacity:.5; cursor:wait; }
  button.ghost { background:var(--soft); color:var(--text); border:1px solid var(--line); }
  pre { background:var(--bg); border:1px solid var(--line); border-radius:8px; padding:12px 14px;
        white-space:pre-wrap; margin:6px 0 16px; }
  .badge.Easy { color:var(--good); } .badge.Medium { color:var(--warn); } .badge.Hard { color:var(--bad); }
  .link-text { color:var(--accent); font-weight:600; }
  .split { display:grid; grid-template-columns:minmax(0,2fr) minmax(0,3fr); gap:18px; align-items:start; }
  @media (max-width:860px) { .split { grid-template-columns:1fr; } nav { padding:10px 14px; } }
  #code { height:420px; }
  .CodeMirror { height:420px; border:1px solid var(--line); border-radius:10px; margin:12px 0; }
  .row { display:flex; flex-wrap:wrap; gap:12px; align-items:center; }
  .dim { color:var(--dim); } .good { color:var(--good); } .bad { color:var(--bad); } .warn { color:var(--warn); }
</style>
<nav>
  <a class="logo" href="/">
    <img src="/static/logo-mark.png" alt="" height="36">
    <img src="/static/logo-name.png" alt="CodeArena" height="21">
  </a>
  {% if session.username %}
  <a class="link {{ 'active' if request.path == '/' or request.path.startswith('/problem') }}" href="/">Problems</a>
  <a class="link {{ 'active' if request.path == '/leaderboard' }}" href="/leaderboard">Leaderboard</a>
  <a class="link {{ 'active' if request.path.startswith('/contest') }}" href="/contests">Contests</a>
  <a class="link {{ 'active' if request.path == '/profile' }}" href="/profile">Profile</a>
  {% if is_admin() %}<a class="link {{ 'active' if request.path.startswith('/admin') }}" href="/admin">Admin</a>{% endif %}
  <div class="user">
    <span class="avatar">{{ session.username[0] }}</span><span>{{ session.username }}</span>
    <a class="link" href="/logout">Logout</a>
  </div>
  {% endif %}
</nav>
<main class="{{ 'wide' if request.path.startswith('/problem') }}">
"""

FOOT = """
</main>
<link href="https://fonts.googleapis.com/css2?family=Space+Grotesk:wght@500;700&display=swap" rel="stylesheet">
<style>
  :root { color-scheme:dark; }   /* dark scrollbars and dropdowns */
  * { scrollbar-width:thin; scrollbar-color:#2f364a transparent; }

  /* fit the screen: navbar and footer stay put, only the middle scrolls */
  body { height:100vh; height:100dvh; min-height:0; overflow:hidden; }
  main { flex:1; min-height:0; overflow-y:auto; max-width:none;
         padding:16px max(16px, calc((100% - 968px) / 2)); }
  main.wide { max-width:none; padding:12px max(16px, calc((100% - 1408px) / 2)); }
  footer { display:flex; justify-content:center; align-items:baseline; gap:14px; padding:8px 16px; }
  .brand { font:700 12px "Space Grotesk", sans-serif; color:var(--dim); letter-spacing:.1em; }
  .tagline { font:700 16px "Space Grotesk", sans-serif; letter-spacing:.04em;
             background:linear-gradient(90deg,#818cf8,#c084fc,#34d399);
             -webkit-background-clip:text; background-clip:text; color:transparent; }

  /* logo */
  .logo { gap:9px; } .logo img { display:block; width:auto; }
  .hero { display:flex; justify-content:space-between; align-items:center; gap:20px;
          background:linear-gradient(110deg, var(--card) 55%, rgba(99,102,241,.16)); }
  .hero img { height:64px; width:auto; }
  @media (max-width:700px) { .hero img { display:none; } }

  /* problem page: each column scrolls on its own */
  .split { height:100%; grid-template-rows:minmax(0,1fr); align-items:stretch; }
  .split > div { min-height:0; overflow-y:auto; }
  .split .card { padding:14px 18px; margin-bottom:12px; }
  .CodeMirror, #code { height:clamp(150px, calc(100vh - 455px), 640px); margin:8px 0; }
  #custom { display:block; height:52px !important; }
  #result { max-height:90px; overflow:auto; margin:0; }

  @media (max-width:860px) {   /* normal scrolling on phones */
    body { height:auto; min-height:100vh; overflow:auto; }
    main { overflow:visible; }
    .split { height:auto; grid-template-rows:none; }
  }
</style>
<script>
  addEventListener("load", () => document.querySelector(".CodeMirror")?.CodeMirror.refresh());
</script>

"""

AUTH = STYLE + """
<div class="card" style="max-width:360px; margin:1vh auto; padding:20px 30px 6px">
  <div style="text-align:center; margin-bottom:12px">
    <img src="/static/logo-mark.png" alt="" style="height:64px; width:auto">
    <img src="/static/logo-tagline.png" alt="CodeArena - Write, Run, Master"
         style="display:block; width:100%; height:auto; margin-top:6px">
  </div>
  <h1>{{ "Welcome back" if title == "Login" else "Create account" }}</h1>
  <p class="dim">{{ "Log in to continue solving." if title == "Login" else "Sign up and start solving." }}</p>
  <form method="post">
    <p><input name="username" placeholder="Username" style="width:100%" required></p>
    <p><input name="password" type="password" placeholder="Password" style="width:100%" required></p>
    <button style="width:100%">{{ title }}</button>
  </form>
  <p class="bad">{{ error }}</p>
  {% if title == "Login" %}<p class="dim">No account? <a href="/signup"><b>Sign up</b></a></p>
  {% else %}<p class="dim">Already have an account? <a href="/login"><b>Log in</b></a></p>{% endif %}
</div>
""" + FOOT

HOME = STYLE + """
{% set done = problems | selectattr("solved") | list | length %}
{% set total = problems | length %}
<div class="card hero">
  <div><h1>Welcome back, {{ session.username }}</h1>
    <span class="dim">Pick a problem and start coding.</span></div>
  <img src="/static/logo-tagline.png" alt="CodeArena - Write, Run, Master">
</div>
<div class="stats">
  <div class="card"><span class="dim">Solved</span><b class="good">{{ done }}</b></div>
  <div class="card"><span class="dim">Remaining</span><b>{{ total - done }}</b></div>
  <div class="card"><span class="dim">Progress</span><b>{{ (100 * done // total) if total else 0 }}%</b>
    <div class="bar"><div style="width:{{ (100 * done // total) if total else 0 }}%"></div></div></div>
</div>
<div class="card">
  <div class="row" style="justify-content:space-between">
    <h3 style="margin:0">Problems</h3><div class="row"><select id="level"><option value="">All levels</option>
      {% for d in ["Easy", "Medium", "Hard"] %}<option>{{ d }}</option>{% endfor %}</select>
      <input id="search" placeholder="Search problems..."></div>
  </div>
  <table>
    <thead><tr><th>#</th><th>Title</th><th>Difficulty</th><th>Status</th></tr></thead>
    <tbody id="list">
    {% for p in problems %}
    <tr><td class="dim">{{ loop.index }}</td><td><a href="/problem/{{ p.id }}"><b>{{ p.title }}</b></a></td>
        <td><span class="badge {{ p.difficulty }}">{{ p.difficulty }}</span></td>
        <td>{% if p.solved %}<span class="badge ok">&#10003; Solved</span>{% else %}<span class="badge">Unsolved</span>{% endif %}</td></tr>
    {% endfor %}
    </tbody>
  </table>
</div>
<script>
const search = document.getElementById("search");
const level = document.getElementById("level");
function filter() {
  const q = search.value.toLowerCase();
  for (const row of document.getElementById("list").rows)
    row.hidden = !row.cells[1].textContent.toLowerCase().includes(q) ||
                 (level.value !== "" && row.cells[2].textContent.trim() !== level.value);
}
search.oninput = filter;
level.onchange = filter;
</script>
""" + FOOT

TIMER = """
<script>
for (const el of document.querySelectorAll("[data-left]")) {
  const end = Date.now() + 1000 * el.dataset.left;
  const tick = () => {
    const t = Math.max(0, Math.round((end - Date.now()) / 1000));
    const d = Math.floor(t / 86400);
    const clock = [Math.floor(t / 3600) % 24, Math.floor(t / 60) % 60, t % 60]
      .map((n) => String(n).padStart(2, "0")).join(":");
    el.textContent = (d ? d + "d " : "") + clock;
    if (t === 0) {
      clearInterval(timer);
      // do not reload the editor page, the typed code would be lost
      if (!document.getElementById("code")) location.reload();
      else el.textContent = "Contest over";
    }
  };
  const timer = setInterval(tick, 1000);
  tick();
}
</script>
"""

PROBLEM = STYLE + """
<link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/codemirror/5.65.16/codemirror.min.css">
<link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/codemirror/5.65.16/theme/dracula.min.css">
<script src="https://cdnjs.cloudflare.com/ajax/libs/codemirror/5.65.16/codemirror.min.js"></script>
<script src="https://cdnjs.cloudflare.com/ajax/libs/codemirror/5.65.16/mode/python/python.min.js"></script>
<script src="https://cdnjs.cloudflare.com/ajax/libs/codemirror/5.65.16/mode/clike/clike.min.js"></script>

<div class="split">
<div>
<div class="card">
  {% if contest %}
  <p style="margin-top:0"><a class="link-text" href="/contest/{{ contest.id }}">&larr; {{ contest.title }}</a>
    <span class="badge Medium" data-left="{{ left }}"></span></p>
  {% else %}
  <p style="margin-top:0"><a class="dim" href="/">&larr; All problems</a></p>
  {% endif %}
  <h3>{{ p.title }} <span class="badge {{ p.difficulty }}">{{ p.difficulty }}</span></h3>
  <p>{{ p.statement }}</p>
  <b>Sample input</b><pre>{{ sample.input }}</pre>
  <b>Sample output</b><pre>{{ sample.output }}</pre>
</div>
</div>
<div>
<div class="card">
  <div class="row">
    <select id="lang">
      {% for key, l in languages.items() %}<option value="{{ key }}">{{ l.name }}</option>{% endfor %}
    </select>
    <span class="dim" style="font-size:13px"><b>Ctrl + Enter</b> also submits..</span>
  </div>
  <textarea id="code" spellcheck="false"></textarea>
  <p class="dim" style="margin:8px 0 4px">Custom input (for Run)</p>
  <textarea id="custom" spellcheck="false" style="height:70px">{{ sample.input }}</textarea>
  <div class="row" style="justify-content:flex-end; margin:8px 0">
    <button id="reset" class="ghost">Reset</button><button id="run" class="ghost">Run</button><button id="btn">Submit</button>
  </div>
  <pre id="result" class="dim">Result will appear here</pre>
  <table id="tests" hidden>
    <thead><tr><th>Test case</th><th>Result</th><th>Time</th></tr></thead>
    <tbody></tbody>
  </table>
</div>
<div class="card">
  <div class="row" style="justify-content:space-between">
    <h4>Previous submissions</h4>
    <form method="post" action="/clear/{{ p.id }}"
          onsubmit="return confirm('Clear the history of this problem? Your solved status and score will remain unchanged')">
      <button class="ghost">Clear</button></form>
  </div>
  <table id="history">
    {% for s in history %}<tr><td>{{ s.time }}</td><td>{{ languages[s.language].name }}</td>
      <td class="{{ 'good' if s.verdict == 'Accepted' else 'bad' }}">{{ s.verdict }}</td>
      <td><a class="link-text" href="/submission/{{ s.id }}">View code</a></td></tr>
    {% else %}<tr id="empty"><td class="dim">None yet</td></tr>{% endfor %}
  </table>
</div>
</div>
</div>
<script>
const STARTERS = {
  python: "# Write your Python code here\\n",
  c: "#include <stdio.h>\\n\\nint main() {\\n    \\n    return 0;\\n}\\n",
  cpp: "#include <iostream>\\nusing namespace std;\\n\\nint main() {\\n    \\n    return 0;\\n}\\n",
  java: "import java.util.*;\\n\\npublic class Main {\\n    public static void main(String[] args) {\\n        \\n    }\\n}\\n"
};
const MODES = {python: "python", c: "text/x-csrc", cpp: "text/x-c++src", java: "text/x-java"};
const btn = document.getElementById("btn");
const runBtn = document.getElementById("run");
const result = document.getElementById("result");
const lang = document.getElementById("lang");
const box = document.getElementById("code");
let current = lang.value;
const TEMPLATES = {...STARTERS};
box.value = STARTERS[current];

// Without internet CodeMirror will not load, so the plain textarea is used
const editor = window.CodeMirror ? CodeMirror.fromTextArea(box,
  {mode: MODES[current], theme: "dracula", lineNumbers: true, indentUnit: 4}) : null;
const getCode = () => editor ? editor.getValue() : box.value;
const setCode = (v) => editor ? editor.setValue(v) : (box.value = v);

// remember the code separately for each language
lang.onchange = () => {
  STARTERS[current] = getCode();
  current = lang.value;
  if (editor) editor.setOption("mode", MODES[current]);
  setCode(STARTERS[current]);
};

// one row per test case; hidden inputs and outputs are never sent to the browser
function showTests(tests) {
  const table = document.getElementById("tests");
  table.tBodies[0].replaceChildren();
  table.hidden = !tests;
  for (const t of tests || []) {
    const row = table.tBodies[0].insertRow();
    row.insertCell().textContent = t.test === 1 ? "1 (sample)" : t.test + " (hidden)";
    const cell = row.insertCell();
    cell.textContent = t.verdict;
    cell.className = t.verdict === "Passed" ? "good" : t.verdict === "Time Limit Exceeded" ? "warn" : "bad";
    row.insertCell().textContent = t.ms === null ? "-" : t.ms + " ms";
  }
}

async function submit() {
  if (btn.disabled) return;
  btn.disabled = runBtn.disabled = true;
  result.className = "dim";
  result.textContent = "Judging...";
  showTests(null);
  try {
    const name = lang.options[lang.selectedIndex].text;
    const res = await fetch("/submit/{{ p.id }}", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({code: getCode(), language: lang.value})
    });
    const data = await res.json();
    const colour = data.verdict === "Accepted" ? "good" : data.verdict === "Time Limit Exceeded" ? "warn" : "bad";
    result.className = colour;
    result.textContent = data.verdict + (data.detail ? "\\n" + data.detail : "");
    showTests(data.tests);
    document.getElementById("empty")?.remove();
    const row = document.getElementById("history").insertRow(0);
    for (const text of ["Just now", name, data.verdict]) row.insertCell().textContent = text;
    row.cells[2].className = colour;
    const view = document.createElement("a");
    view.href = "/submission/" + data.id;
    view.className = "link-text";
    view.textContent = "View code";
    row.insertCell().append(view);
  } catch (e) {
    result.className = "bad";
    result.textContent = "Could not reach the server or you were logged out, refresh the page";
  }
  btn.disabled = runBtn.disabled = false;
}
btn.onclick = submit;

// Run: execute with your own input, nothing is saved
async function runCode() {
  if (btn.disabled) return;
  btn.disabled = runBtn.disabled = true;
  result.className = "dim";
  result.textContent = "Running...";
  showTests(null);
  try {
    const res = await fetch("/run", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({code: getCode(), language: lang.value, input: document.getElementById("custom").value})
    });
    const data = await res.json();
    const ok = data.verdict === "Output";
    result.className = ok ? "" : "bad";
    result.textContent = data.verdict + ":\\n" + (data.detail || (ok ? "(no output)" : ""));
  } catch (e) {
    result.className = "bad";
    result.textContent = "Could not reach the server or you were logged out, refresh the page";
  }
  btn.disabled = runBtn.disabled = false;
}
runBtn.onclick = runCode;
document.getElementById("reset").onclick = () => {
  if (confirm("Replace your code with the starter template?")) setCode(TEMPLATES[lang.value]);
};
document.addEventListener("keydown", (e) => {
  if ((e.ctrlKey || e.metaKey) && e.key === "Enter") { e.preventDefault(); submit(); }
}, true);
</script>
""" + TIMER + FOOT

BOARD = STYLE + """
<div class="head"><h1>Leaderboard</h1>
  <span class="dim">Ties are ranked by who reached that score first.</span></div>
<div class="card">
<table>
  <thead><tr><th>Rank</th><th>User</th><th>Solved</th></tr></thead>
  <tbody>
  {% for u in users %}
  <tr><td>{% if loop.index <= 3 %}<span style="font-size:20px">{{ ["&#129351;", "&#129352;", "&#129353;"][loop.index0] | safe }}</span>{% else %}{{ loop.index }}{% endif %}</td>
      <td><span class="avatar">{{ u.username[0] }}</span>&nbsp; <b>{{ u.username }}</b>
          {% if u.id == session.user_id %}<span class="badge">you</span>{% endif %}</td>
      <td><span class="badge ok">{{ u.solved }}</span></td></tr>
  {% endfor %}
  </tbody>
</table>
</div>
""" + FOOT

ADMIN = STYLE + """
<div class="card">
  {% if editing %}<p style="margin-top:0"><a class="dim" href="/admin">&larr; Cancel</a></p>{% endif %}
  <h3>{{ "Edit problem" if editing else "Add problem" }}</h3>
  {% if editing %}<p class="warn">Old submissions are not re-judged after changing test cases.</p>{% endif %}
  <form method="post">
    <p><input name="title" placeholder="Title" value="{{ form.get('title', '') }}" style="width:100%; box-sizing:border-box" required></p>
    <p><textarea name="statement" placeholder="Statement (mention input format and limits)" style="height:90px" required>{{ form.get('statement', '') }}</textarea></p>
    <p><select name="difficulty">{% for d in ["Easy", "Medium", "Hard"] %}
      <option {{ 'selected' if form.get('difficulty') == d }}>{{ d }}</option>{% endfor %}</select></p>
    <p class="dim">Test cases: the first one is shown to users as the sample. Leave unused ones empty.</p>
    {% for n in range(rows) %}
    <div class="row" style="flex-wrap:nowrap">
      <textarea name="input{{ n }}" placeholder="Input {{ n + 1 }}" style="height:60px">{{ form.get('input%d' % n, '') }}</textarea>
      <textarea name="output{{ n }}" placeholder="Output {{ n + 1 }}" style="height:60px">{{ form.get('output%d' % n, '') }}</textarea>
    </div>
    {% endfor %}
    <p><button>{{ "Save changes" if editing else "Add problem" }}</button></p>
  </form>
  <p class="bad">{{ error }}</p>
</div>
{% if not editing %}
<div class="card">
  <h3>Existing problems</h3>
  <table>
    {% for p in problems %}
    <tr><td>{{ p.title }}</td><td><a class="link-text" href="/admin/edit/{{ p.id }}">Edit</a></td><td>
      <form method="post" action="/admin/difficulty/{{ p.id }}">
        <select name="difficulty" onchange="this.form.submit()">{% for d in ["Easy", "Medium", "Hard"] %}
          <option {{ 'selected' if p.difficulty == d }}>{{ d }}</option>{% endfor %}</select></form></td><td>
      <form method="post" action="/admin/delete/{{ p.id }}" onsubmit="return confirm('Delete this problem and its submissions?')">
        <button style="background:var(--bad)">Delete</button></form></td></tr>
    {% endfor %}
  </table>
</div>
{% endif %}
""" + FOOT


CONTESTS = STYLE + """
<div class="head row" style="justify-content:space-between">
  <div><h1>Contests</h1><span class="dim">Solve against the clock.</span></div>
  {% if is_admin() %}<a href="/contests/new"><button>New contest</button></a>{% endif %}
</div>
<div class="card">
<table>
  <thead><tr><th>Contest</th><th>Starts</th><th>Ends</th><th>Status</th><th></th></tr></thead>
  <tbody>
  {% for c in contests %}
  <tr><td><a href="/contest/{{ c.id }}"><b>{{ c.title }}</b></a></td><td>{{ c.start[:16] }}</td><td>{{ c.end[:16] }}</td>
    <td>{% if c.start > time %}<span class="badge Medium">Upcoming</span>{% elif c.end > time %}<span class="badge ok">Live</span>
        {% else %}<span class="badge">Ended</span>{% endif %}</td>
    <td>{% if is_admin() %}<form method="post" action="/contests/delete/{{ c.id }}" onsubmit="return confirm('Delete this contest?')">
        <button class="ghost">Delete</button></form>{% endif %}</td></tr>
  {% else %}<tr><td class="dim" colspan="5">No contests yet</td></tr>{% endfor %}
  </tbody>
</table>
</div>
""" + FOOT

CONTEST = STYLE + """
<div class="head"><h1>{{ c.title }}</h1>
  <span class="dim">{{ c.start[:16] }} to {{ c.end[:16] }}</span></div>
<div class="card">
  {% if not started %}<h3>Starts in <span class="warn" data-left="{{ left }}"></span></h3>
    <span class="dim">Problems appear when the contest starts.</span>
  {% elif not ended %}<h3>Time left <span class="good" data-left="{{ left }}"></span></h3>
  {% else %}<h3 class="dim">Contest ended</h3>{% endif %}
  {% if started %}
  <table>
    {% for p in problems %}
    <tr><td>{{ loop.index }}</td><td><a href="/problem/{{ p.id }}"><b>{{ p.title }}</b></a></td>
      <td><span class="badge {{ p.difficulty }}">{{ p.difficulty }}</span></td>
      <td>{% if p.id in mine %}<span class="badge ok">&#10003; Solved</span>{% endif %}</td></tr>
    {% endfor %}
  </table>
  {% endif %}
</div>
{% if started %}
<div class="card">
  <h3>Standings</h3>
  <p class="dim">The more you solve, the higher you rank. If tied, the one with lower penalty ranks higher. Refresh to update.</p>
  <table>
    <thead><tr><th>Rank</th><th>User</th><th>Solved</th><th>Penalty</th></tr></thead>
    <tbody>
    {% for r in standings %}
    <tr><td>{{ loop.index }}</td><td>{{ r.username }}{% if r.id == session.user_id %} <span class="badge">you</span>{% endif %}</td>
      <td>{{ r.solved }}</td><td>{{ r.penalty }}</td></tr>
    {% else %}<tr><td class="dim" colspan="4">No submissions yet</td></tr>{% endfor %}
    </tbody>
  </table>
</div>
{% endif %}
""" + TIMER + FOOT

NEW_CONTEST = STYLE + """
<div class="card">
  <p style="margin-top:0"><a class="dim" href="/contests">&larr; Contests</a></p>
  <h3>New contest</h3>
  <form method="post">
    <p><input name="title" placeholder="Title" value="{{ form.get('title', '') }}" style="width:100%" maxlength="80" required></p>
    <div class="row">
      <label>Start <input type="datetime-local" name="start" value="{{ form.get('start', '') }}" required></label>
      <label>Duration (minutes) <input type="number" name="minutes" min="1" max="10080" value="{{ form.get('minutes', '60') }}" required></label>
    </div>
    <p class="warn">Selected problems are hidden from the practice list until the contest ends. New, unseen problems work best.</p>
    {% for p in problems %}
    <label style="display:block"><input type="checkbox" name="problem" value="{{ p.id }}" {{ 'checked' if p.id|string in chosen }}> {{ p.title }}
      <span class="badge {{ p.difficulty }}">{{ p.difficulty }}</span></label>
    {% endfor %}
    <p><button>Create contest</button></p>
  </form>
  <p class="bad">{{ error }}</p>
</div>
""" + FOOT

PROFILE = STYLE + """
<div class="head"><h1><span class="avatar">{{ session.username[0] }}</span> {{ session.username }}</h1></div>
<div class="stats">
  <div class="card"><span class="dim">Problems solved</span><b class="good">{{ solved.values() | sum }}</b></div>
  <div class="card"><span class="dim">Submissions</span><b>{{ total }}</b></div>
  <div class="card"><span class="dim">Acceptance rate</span><b>{{ (100 * accepted // total) if total else 0 }}%</b></div>
</div>
<div class="card">
  <h3>Solved by difficulty</h3>
  <div class="row">{% for d, n in solved.items() %}<span class="badge {{ d }}">{{ d }}: {{ n }}</span>{% endfor %}</div>
</div>
<div class="card">
  <h3>Contest history</h3>
    <p class="dim" style="border-left:3px solid var(--accent); padding-left:12px">
    
    <b>Penalty:</b> Solve time + (5 × wrong attempts). Compile errors and unsolved problems are ignored<br>
    <i>Example: You solved the problem at 5 min after 2 wrong attempts; Penalty = 5 + (5 x 2) = 15</i>
  </p>
  {% for h in history %}
  <p style="margin:18px 0 4px"><a class="link-text" href="/contest/{{ h.c.id }}">{{ h.c.title }}</a>
    <span class="dim">&middot; {{ h.c.start[:16] }}</span>
    <span class="badge ok">Solved {{ h.solved }}/{{ h.problems | length }}</span>
    <span class="badge">Rank {{ h.rank }} of {{ h.players }}</span>
    <span class="badge">Penalty {{ h.penalty }}</span>
    {% if h.c.end > time %}<span class="badge Medium">Live</span>{% endif %}</p>
  <table>
    {% for p in h.problems %}
    <tr><td><a href="/problem/{{ p.id }}">{{ p.title }}</a></td>
      <td class="{{ 'good' if p.accepted else 'dim' }}">{{ 'Solved' if p.accepted else 'Not solved' if p.sid else 'Not attempted' }}</td>
      <td>{% if p.sid %}<a class="link-text" href="/submission/{{ p.sid }}">View code</a>{% endif %}</td></tr>
    {% endfor %}
  </table>
  {% else %}<span class="dim">No contests yet</span>{% endfor %}
</div>
<div class="card">
  <div class="row" style="justify-content:space-between">
    <h3>Recent submissions</h3>
    <form method="post" action="/clear"
          onsubmit="return confirm('Clear all your submission history? Your solved status and score will remain unchanged')">
      <button class="ghost">Clear all</button></form>
  </div>
  <table>
    {% for s in recent %}
    <tr><td>{{ s.time }}</td><td><a href="/problem/{{ s.problem_id }}">{{ s.title }}</a></td>
      <td>{{ languages[s.language].name }}</td>
      <td class="{{ 'good' if s.verdict == 'Accepted' else 'bad' }}">{{ s.verdict }}</td>
      <td><a class="link-text" href="/submission/{{ s.id }}">View code</a></td></tr>
    {% else %}<tr><td class="dim">None yet</td></tr>{% endfor %}
  </table>
</div>
""" + FOOT

CODE = STYLE + """
<div class="card">
  <p style="margin-top:0"><a class="dim" href="/problem/{{ s.problem_id }}">&larr; Back to problem</a></p>
  <h3>{{ s.title }}</h3>
  <p class="dim">{{ languages[s.language].name }} &middot; {{ s.time }} &middot;
    <span class="{{ 'good' if s.verdict == 'Accepted' else 'bad' }}">{{ s.verdict }}</span></p>
  <pre id="source">{{ s.code }}</pre>
  <button onclick="navigator.clipboard.writeText(document.getElementById('source').textContent); this.textContent='Copied'">Copy code</button>
</div>
""" + FOOT


@app.context_processor
def template_helpers():
    return {"is_admin": is_admin}


def read_problem_form():
    """Return (form, title, statement, tests, difficulty, error) from the add/edit form."""
    form = {k: v.replace("\r\n", "\n") for k, v in request.form.items()}
    title, statement = form.get("title", "").strip(), form.get("statement", "").strip()
    difficulty = form.get("difficulty", "Easy")
    if difficulty not in DIFFICULTIES:
        abort(400)
    tests = []
    for n in range(form_rows(form)):
        test_input, output = form.get(f"input{n}", ""), form.get(f"output{n}", "").strip()
        if output:
            tests.append((test_input.rstrip("\n") + "\n", output))
    error = ""
    if not title or not statement or not tests:
        error = "Title, statement and at least one test case with output are required"
    return form, title, statement, tests, difficulty, error


def form_rows(form):
    # at least 5 test case rows, more if the problem already has more
    used = [int(k[5:]) + 1 for k in form if k.startswith("input") and k[5:].isdecimal()]
    return min(max([5, *used]), 100)


def admin_page(form, error="", editing=False):
    problems = query("SELECT * FROM problems ORDER BY id")
    return render_template_string(ADMIN, problems=problems, error=error, form=form,
                                  editing=editing, rows=form_rows(form))


@app.route("/admin", methods=["GET", "POST"])
def admin():
    if not is_admin():
        abort(403)
    if request.method == "GET":
        return admin_page({})
    form, title, statement, tests, difficulty, error = read_problem_form()
    if not error:
        try:
            add_problem(title, statement, tests, difficulty)
            return redirect("/admin")
        except sqlite3.IntegrityError:
            error = "A problem with this title already exists"
    return admin_page(form, error)


@app.route("/admin/edit/<int:pid>", methods=["GET", "POST"])
def edit_problem(pid):
    if not is_admin():
        abort(403)
    found = query("SELECT * FROM problems WHERE id = ?", (pid,))
    if not found:
        abort(404)
    if request.method == "GET":
        form = {key: found[0][key] for key in ("title", "statement", "difficulty")}
        tests = query("SELECT * FROM testcases WHERE problem_id = ? ORDER BY id", (pid,))
        for n, test in enumerate(tests):
            form[f"input{n}"] = test["input"].rstrip("\n")
            form[f"output{n}"] = test["output"]
        return admin_page(form, editing=True)
    form, title, statement, tests, difficulty, error = read_problem_form()
    if not error:
        try:
            update_problem(pid, title, statement, tests, difficulty)
            return redirect("/admin")
        except sqlite3.IntegrityError:
            error = "A problem with this title already exists"
    return admin_page(form, error, editing=True)


@app.post("/admin/difficulty/<int:pid>")
def set_difficulty(pid):
    if not is_admin():
        abort(403)
    if request.form.get("difficulty") not in DIFFICULTIES:
        abort(400)
    query("UPDATE problems SET difficulty = ? WHERE id = ?", (request.form["difficulty"], pid))
    return redirect("/admin")


@app.post("/admin/delete/<int:pid>")
def delete_problem(pid):
    if not is_admin():
        abort(403)
    for table, column in (("contest_problems", "problem_id"), ("testcases", "problem_id"), ("submissions", "problem_id"), ("problems", "id")):
        query(f"DELETE FROM {table} WHERE {column} = ?", (pid,))
    return redirect("/admin")


def docker(args, stdin="", timeout=30):
    return subprocess.run(["docker", *args], input=stdin, capture_output=True,
                          encoding="utf-8", errors="replace", timeout=timeout)


def sandbox(image, folder, script, stdin="", writable=False, memory="256m", timeout=30):
    """Run a shell script in a fresh container that only sees the submission folder."""
    name = "codearena-" + uuid.uuid4().hex
    args = ["run", "--rm", "-i", "--init", "--pull", "never", "--name", name,
            "--network", "none",                      # no internet
            "--memory", memory, "--memory-swap", memory,
            "--cpus", "1", "--pids-limit", "128",     # no fork bombs
            "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            "--user", "65534:65534",                  # not root
            "--read-only", "--tmpfs", "/tmp:size=16m",
            "--ulimit", "fsize=20000000",
            "-v", f"{folder}:/code" + ("" if writable else ":ro"), "-w", "/code",
            image, "sh", "-c", script]
    try:
        return docker(args, stdin, timeout)
    finally:
        # killing the docker command does not stop the container, so remove it too
        docker(["rm", "-f", name])


def judge(code, tests, language):
    lang = LANGUAGES[language]
    try:
        if docker(["image", "inspect", lang["image"]]).returncode != 0:
            return {"verdict": "Judge Error",
                    "detail": f"Start Docker Desktop and run: docker pull {lang['image']}"}

        with tempfile.TemporaryDirectory() as folder:
            os.chmod(folder, 0o777)  # the unprivileged container user must be able to use it
            with open(os.path.join(folder, lang["file"]), "w", encoding="utf-8") as f:
                f.write(code)

            if lang["compile"]:
                try:
                    build = sandbox(lang["image"], folder,
                                    f"{lang['compile']} 2>/tmp/err; s=$?; head -c 1500 /tmp/err >&2; exit $s",
                                    writable=True, memory="512m", timeout=60)
                except subprocess.TimeoutExpired:
                    return {"verdict": "Compile Error", "detail": "Compilation took too long"}
                if build.returncode != 0:
                    return {"verdict": "Compile Error", "detail": build.stderr}

            # time is measured inside the container, so container start-up is not counted
            # output is cut off so that a printing loop cannot fill up the server's memory
            # the last line of stderr is always our own: the run time in milliseconds
            script = ("t0=$(date +%s%N); "
                      f"timeout -s KILL {lang['limit']} {lang['run']} >/tmp/out 2>/tmp/err; s=$?; "
                      "t1=$(date +%s%N); head -c 65536 /tmp/out; tail -c 1000 /tmp/err >&2; "
                      "printf '\\n%s' $(( (t1 - t0) / 1000000 )) >&2; exit $s")

            results, first_error = [], ""
            for number, test in enumerate(tests, start=1):
                ms, errors = None, ""
                try:
                    run = sandbox(lang["image"], folder, script, stdin=test["input"])
                except subprocess.TimeoutExpired:
                    verdict = "Time Limit Exceeded"
                else:
                    if run.returncode == 125:
                        return {"verdict": "Judge Error", "detail": run.stderr[-500:]}
                    errors, _, last = run.stderr.rpartition("\n")
                    ms = int(last) if last.isdecimal() else None
                    if run.returncode == 137:  # killed: either too slow or out of memory
                        slow = ms is None or ms >= lang["limit"] * 1000
                        verdict = "Time Limit Exceeded" if slow else "Memory Limit Exceeded"
                    elif run.returncode != 0:
                        verdict = "Runtime Error"
                        errors = errors or "Crashed or printed too much output"
                    elif test["output"] is None:  # Run button
                        return {"verdict": "Output", "detail": run.stdout}
                    else:
                        verdict = "Passed" if run.stdout.strip() == test["output"] else "Wrong Answer"

                if test["output"] is None:  # Run button that failed
                    return {"verdict": verdict, "detail": errors}
                # error text is shown for the sample only: it could be used to print hidden inputs
                if number == 1 and verdict == "Runtime Error":
                    first_error = errors
                results.append({"test": number, "verdict": verdict, "ms": ms})
    except FileNotFoundError:
        return {"verdict": "Judge Error", "detail": "Docker not found, install Docker Desktop"}
    except subprocess.TimeoutExpired:
        return {"verdict": "Judge Error", "detail": "Docker is not responding"}

    passed = sum(r["verdict"] == "Passed" for r in results)
    verdict = next((r["verdict"] for r in results if r["verdict"] != "Passed"), "Accepted")
    detail = f"{passed}/{len(results)} tests passed" + (f"\n{first_error}" if first_error else "")
    return {"verdict": verdict, "detail": detail, "tests": results}


def log_in(user_id, username):
    session.clear()
    session["user_id"] = user_id
    session["username"] = username
    return redirect("/")


@app.before_request
def require_login():
    if request.endpoint not in ("login", "signup", "static") and "user_id" not in session:
        return redirect("/login")


@app.route("/signup", methods=["GET", "POST"])
def signup():
    error = ""
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        if len(username) < 3 or len(password) < 6:
            error = "Username needs at least 3 characters and password at least 6"
        else:
            try:
                query("INSERT INTO users (username, password) VALUES (?, ?)",
                      (username, generate_password_hash(password)))
            except sqlite3.IntegrityError:
                error = "This username is already taken"
            else:
                user = query("SELECT id FROM users WHERE username = ?", (username,))[0]
                return log_in(user["id"], username)
    return render_template_string(AUTH, title="Signup", error=error)


@app.route("/login", methods=["GET", "POST"])
def login():
    error = ""
    if request.method == "POST":
        rows = query("SELECT * FROM users WHERE username = ?", (request.form.get("username", "").strip(),))
        if rows and check_password_hash(rows[0]["password"], request.form.get("password", "")):
            return log_in(rows[0]["id"], rows[0]["username"])
        error = "Wrong username or password"
    return render_template_string(AUTH, title="Login", error=error)


@app.get("/logout")
def logout():
    session.clear()
    return redirect("/login")


@app.get("/")
def home():
    problems = query("SELECT p.*, EXISTS(SELECT 1 FROM submissions s WHERE s.problem_id = p.id "
                     "AND s.user_id = ? AND s.verdict = 'Accepted' AND s.contest_id IS NULL) AS solved FROM problems p "
                     "WHERE p.id NOT IN (SELECT cp.problem_id FROM contest_problems cp "
                     "JOIN contests c ON c.id = cp.contest_id WHERE c.end > ?) ORDER BY p.id",
                     (session["user_id"], now()))
    return render_template_string(HOME, problems=problems)


@app.get("/leaderboard")
def leaderboard():
    # count each solved problem once per user, with the first time it was solved
    users = query("""
        SELECT u.id, u.username, COUNT(f.problem_id) AS solved
        FROM users u
        LEFT JOIN (SELECT user_id, problem_id, MIN(id) AS first_id FROM submissions
                   WHERE verdict = 'Accepted' AND contest_id IS NULL GROUP BY user_id, problem_id) f ON f.user_id = u.id
        GROUP BY u.id
        ORDER BY solved DESC, MAX(f.first_id), u.id
    """)
    return render_template_string(BOARD, users=users)


def contest_history(uid):
    """One entry per contest the user submitted in, newest first."""
    entries = []
    for c in query("SELECT * FROM contests WHERE id IN (SELECT contest_id FROM submissions WHERE user_id = ?) "
                   "ORDER BY start DESC", (uid,)):
        table = standings(c)
        rank, row = next((n, r) for n, r in enumerate(table, start=1) if r["id"] == uid)
        # per problem: the accepted submission if there is one, otherwise the latest attempt
        problems = query(
            "SELECT p.id, p.title, s.id AS sid, s.verdict = 'Accepted' AS accepted "
            "FROM contest_problems cp JOIN problems p ON p.id = cp.problem_id "
            "LEFT JOIN submissions s ON s.id = (SELECT id FROM submissions WHERE contest_id = cp.contest_id "
            "AND problem_id = p.id AND user_id = ? ORDER BY verdict = 'Accepted' DESC, id DESC LIMIT 1) "
            "WHERE cp.contest_id = ? ORDER BY p.id", (uid, c["id"]))
        entries.append({"c": c, "rank": rank, "players": len(table), "solved": row["solved"],
                        "penalty": row["penalty"], "problems": problems})
    return entries


@app.get("/profile")
def profile():
    uid = session["user_id"]
    counts = query("SELECT COUNT(*) AS total, COALESCE(SUM(verdict = 'Accepted'), 0) AS accepted "
                   "FROM submissions WHERE user_id = ? AND contest_id IS NULL", (uid,))[0]
    solved = dict.fromkeys(DIFFICULTIES, 0)
    for row in query("SELECT difficulty, COUNT(*) AS n FROM problems WHERE id IN (SELECT problem_id FROM submissions "
                     "WHERE user_id = ? AND verdict = 'Accepted' AND contest_id IS NULL) GROUP BY difficulty", (uid,)):
        solved[row["difficulty"]] = row["n"]
    recent = query("SELECT s.*, p.title FROM submissions s JOIN problems p ON p.id = s.problem_id "
                   "WHERE s.user_id = ? AND s.hidden = 0 AND s.contest_id IS NULL ORDER BY s.id DESC LIMIT 15", (uid,))
    return render_template_string(PROFILE, total=counts["total"], accepted=counts["accepted"],
                                  solved=solved, recent=recent, languages=LANGUAGES,
                                  history=contest_history(uid), time=now())


@app.get("/submission/<int:sid>")
def submission(sid):
    # users can only open their own code
    rows = query("SELECT s.*, p.title FROM submissions s JOIN problems p ON p.id = s.problem_id "
                 "WHERE s.id = ? AND s.user_id = ?", (sid, session["user_id"]))
    if not rows:
        abort(404)
    return render_template_string(CODE, s=rows[0], languages=LANGUAGES)


def standings(contest):
    """Rank participants by problems solved, then penalty minutes."""
    start = datetime.strptime(contest["start"], TIME_FORMAT)
    table, wrong, done = {}, {}, set()
    for s in query("SELECT s.*, u.username FROM submissions s JOIN users u ON u.id = s.user_id "
                   "WHERE s.contest_id = ? ORDER BY s.time, s.id", (contest["id"],)):
        row = table.setdefault(s["user_id"], {"id": s["user_id"], "username": s["username"], "solved": 0, "penalty": 0})
        key = (s["user_id"], s["problem_id"])
        if key in done or s["verdict"] in ("Compile Error", "Judge Error"):
            continue
        if s["verdict"] != "Accepted":
            wrong[key] = wrong.get(key, 0) + 1
            continue
        done.add(key)
        minutes = int((datetime.strptime(s["time"], TIME_FORMAT) - start).total_seconds() // 60)
        row["solved"] += 1
        row["penalty"] += minutes + WRONG_PENALTY * wrong.get(key, 0)
    return sorted(table.values(), key=lambda r: (-r["solved"], r["penalty"], r["username"]))


@app.get("/contests")
def contests():
    return render_template_string(CONTESTS, contests=query("SELECT * FROM contests ORDER BY start DESC"), time=now())


@app.get("/contest/<int:cid>")
def contest_page(cid):
    found = query("SELECT * FROM contests WHERE id = ?", (cid,))
    if not found:
        abort(404)
    c, time_now = found[0], now()
    started, ended = c["start"] <= time_now, c["end"] <= time_now
    problems = query("SELECT p.* FROM problems p JOIN contest_problems cp ON cp.problem_id = p.id "
                     "WHERE cp.contest_id = ? ORDER BY p.id", (cid,))
    mine = {r["problem_id"] for r in query("SELECT problem_id FROM submissions WHERE contest_id = ? AND user_id = ? "
                                           "AND verdict = 'Accepted'", (cid, session["user_id"]))}
    return render_template_string(CONTEST, c=c, started=started, ended=ended, problems=problems, mine=mine,
                                  left=seconds_until(c["end"] if started else c["start"]),
                                  standings=standings(c), penalty=WRONG_PENALTY)


@app.route("/contests/new", methods=["GET", "POST"])
def new_contest():
    if not is_admin():
        abort(403)
    error, chosen = "", []
    if request.method == "POST":
        title, chosen = request.form.get("title", "").strip(), request.form.getlist("problem")
        try:
            start = datetime.strptime(request.form.get("start", ""), "%Y-%m-%dT%H:%M")
            minutes = int(request.form.get("minutes", ""))
            ids = sorted({int(x) for x in chosen})
        except ValueError:
            start, minutes, ids = None, 0, []
        if not title or not start or not 1 <= minutes <= 10080 or not ids:
            error = "Give a title, a start time, a duration and at least one problem"
        else:
            begin = start.strftime(TIME_FORMAT)
            end = (start + timedelta(minutes=minutes)).strftime(TIME_FORMAT)
            marks = ",".join("?" * len(ids))
            if end <= now():
                error = "The contest would already be over, pick a later time"
            elif len(query(f"SELECT id FROM problems WHERE id IN ({marks})", ids)) != len(ids):
                error = "A selected problem no longer exists"
            elif query("SELECT 1 FROM contest_problems cp JOIN contests c ON c.id = cp.contest_id "
                       f"WHERE cp.problem_id IN ({marks}) AND c.end > ?", (*ids, now())):
                error = "A selected problem is already in a running or upcoming contest"
            else:
                with closing(sqlite3.connect(DB)) as con, con:
                    cid = con.execute("INSERT INTO contests (title, start, end) VALUES (?, ?, ?)",
                                      (title, begin, end)).lastrowid
                    con.executemany("INSERT INTO contest_problems VALUES (?, ?)", [(cid, pid) for pid in ids])
                return redirect("/contests")
    return render_template_string(NEW_CONTEST, problems=query("SELECT * FROM problems ORDER BY id"),
                                  form=request.form, chosen=chosen, error=error)


@app.post("/contests/delete/<int:cid>")
def delete_contest(cid):
    if not is_admin():
        abort(403)
    with closing(sqlite3.connect(DB)) as con, con:
        con.execute("UPDATE submissions SET contest_id = -1 WHERE contest_id = ?", (cid,))
        con.execute("DELETE FROM contest_problems WHERE contest_id = ?", (cid,))
        con.execute("DELETE FROM contests WHERE id = ?", (cid,))
    return redirect("/contests")


@app.post("/clear")
def clear_all():
    query("UPDATE submissions SET hidden = 1 WHERE user_id = ?", (session["user_id"],))
    return redirect("/profile")


@app.post("/clear/<int:pid>")
def clear_problem(pid):
    query("UPDATE submissions SET hidden = 1 WHERE user_id = ? AND problem_id = ?", (session["user_id"], pid))
    return redirect(f"/problem/{pid}")


@app.post("/run")
def run_code():
    data = request.get_json(silent=True) or {}
    language = data.get("language", "python")
    if language not in LANGUAGES:
        abort(400)
    test = {"input": data.get("input", "")[:10000].rstrip("\n") + "\n", "output": None}
    return jsonify(judge(data.get("code", ""), [test], language))


@app.get("/problem/<int:pid>")
def problem(pid):
    rows = query("SELECT * FROM problems WHERE id = ?", (pid,))
    if not rows:
        abort(404)
    contest = check_not_locked(pid)
    sample = query("SELECT * FROM testcases WHERE problem_id = ? ORDER BY id LIMIT 1", (pid,))[0]
    history = query("SELECT * FROM submissions WHERE problem_id = ? AND user_id = ? AND hidden = 0 ORDER BY id DESC LIMIT 10",
                    (pid, session["user_id"]))
    return render_template_string(PROBLEM, p=rows[0], sample=sample, history=history,
                                  languages=LANGUAGES, contest=contest,
                                  left=seconds_until(contest["end"]) if contest else 0)


@app.post("/submit/<int:pid>")
def submit(pid):
    tests = query("SELECT * FROM testcases WHERE problem_id = ? ORDER BY id", (pid,))
    if not tests:
        abort(404)
    contest = check_not_locked(pid)
    received = now()  # contest time is when the code arrived, not when judging finished
    contest_id = contest["id"] if contest and contest["start"] <= received else None
    data = request.get_json(silent=True) or {}
    code, language = data.get("code", ""), data.get("language", "python")
    if language not in LANGUAGES:
        abort(400)
    result = judge(code, tests, language)
    with closing(sqlite3.connect(DB)) as con, con:
        result["id"] = con.execute(
            "INSERT INTO submissions (problem_id, user_id, code, verdict, language, time, contest_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (pid, session["user_id"], code, result["verdict"], language, received, contest_id)).lastrowid
    return jsonify(result)


init_db()

if __name__ == "__main__":
    # "python app.py admin <username>" makes that user an admin
    if len(sys.argv) == 3 and sys.argv[1] == "admin":
        if not query("SELECT 1 FROM users WHERE username = ?", (sys.argv[2],)):
            sys.exit("No such user. Sign up on the website first.")
        query("UPDATE users SET is_admin = 1 WHERE username = ?", (sys.argv[2],))
        sys.exit(f"{sys.argv[2]} is now an admin")
    app.run(host="127.0.0.1", port=5000)
