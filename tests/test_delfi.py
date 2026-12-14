"""Tests for delfi. Standard library only: python -m unittest discover -s tests"""

from __future__ import annotations

import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))

from delfi import classify, cli, db, hooks, judge, scoring, signatures, survival  # noqa: E402
from delfi.util import norm_path, parse_probability  # noqa: E402


class SignatureTests(unittest.TestCase):
    def check(self, command, signature, action, stack, critical=True):
        info = signatures.classify_command(command)
        self.assertEqual(info["signature"], signature, command)
        self.assertEqual(info["action"], action, command)
        self.assertEqual(info["stack"], stack, command)
        self.assertEqual(info["critical"], critical, command)

    def test_dotnet_and_msbuild(self):
        self.check("dotnet test Portal.Tests/Portal.Tests.vbproj -c Release", "dotnet test", "test", "dotnet")
        self.check('"C:\\Program Files\\Microsoft Visual Studio\\MSBuild.exe" Portal.sln /p:Configuration=Debug',
                   "msbuild", "build", "dotnet")
        self.check("dotnet ef database update", "dotnet ef database", "migration", "dotnet")
        self.check("sqlcmd -S localhost -d pm -i migrations/0042_dates.sql", "sqlcmd", "migration", "sql")

    def test_php_flutter_node(self):
        self.check("php artisan migrate --force", "php artisan migrate", "migration", "php")
        self.check("vendor/bin/phpunit --filter Appointments", "phpunit", "test", "php")
        self.check("flutter build apk --release", "flutter build", "build", "flutter")
        self.check("flutter analyze", "flutter analyze", "lint", "flutter")
        self.check("cd app && npm run build", "npm run build", "build", "node")

    def test_read_only_and_ordinary(self):
        info = signatures.classify_command("git status && ls -la")
        self.assertTrue(info["read_only"])
        self.assertFalse(info["critical"])
        info = signatures.classify_command("python scripts/seed.py")
        self.assertFalse(info["read_only"])
        self.assertFalse(info["critical"])

    def test_file_stack(self):
        self.assertEqual(signatures.dominant_stack(["a/AppointmentsController.vb", "README.md"]), "dotnet")
        self.assertEqual(signatures.dominant_stack(["lib/main.dart"]), "flutter")
        self.assertEqual(signatures.dominant_stack(["views/list.blade.php"]), "php")


class ClassifierTests(unittest.TestCase):
    def test_labels(self):
        cases = {
            "perfetto, funziona": "accepted",
            "ok grazie": "accepted",
            "ok funziona, ora aggiungi il filtro per medico": "accepted",
            "il formato data deve essere gg/mm/aaaa": "correction",
            "non funziona, dà errore 500": "correction",
            "funziona ma manca il filtro per stato": "correction",
            "it doesn't compile": "correction",
            "looks good, thanks": "accepted",
            "ora aggiungi anche l'export in excel": "new_request",
            "che ne pensi di redis?": "unclear",
        }
        for text, label in cases.items():
            self.assertEqual(classify.classify_reply(text), label, text)


class UtilTests(unittest.TestCase):
    def test_probability(self):
        self.assertAlmostEqual(parse_probability("0.85"), 0.85)
        self.assertAlmostEqual(parse_probability("85%"), 0.85)
        self.assertAlmostEqual(parse_probability("85"), 0.85)
        self.assertAlmostEqual(parse_probability("1"), 0.99)
        self.assertAlmostEqual(parse_probability("0,7"), 0.7)
        with self.assertRaises(ValueError):
            parse_probability("150%")


class ScoringTests(unittest.TestCase):
    def test_metrics(self):
        ps, ys = [0.9, 0.9, 0.9, 0.9, 0.2], [1, 1, 0, 1, 0]
        m = scoring.summarize(ps, ys)
        self.assertEqual(m["n"], 5)
        self.assertAlmostEqual(m["brier"], (0.01 * 3 + 0.81 + 0.04) / 5)
        # Successes (0.9 x3) vs failures (0.9, 0.2): ties count half -> 4.5 / 6.
        self.assertAlmostEqual(m["auroc"], 0.75)
        self.assertIsNone(scoring.skill_score([0.9, 0.9], [1, 1]))

    def test_profile_needs_data(self):
        rows = [dict(kind="task", status="won", outcome=1, p=0.9, category="task:dotnet", deferred=0,
                     sampled=0, survival_rate=None)] * 5
        self.assertEqual(scoring.profile(rows), "")
        rows = rows * 2 + [dict(kind="task", status="lost", outcome=0, p=0.9, category="task:dotnet",
                                deferred=0, sampled=0, survival_rate=None)] * 10
        self.assertIn("Overconfident", scoring.profile(rows))


class Sandbox(unittest.TestCase):
    """Runs hooks and the CLI against a throwaway DELFI_HOME and project."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.project = self.tmp / "portal"
        self.project.mkdir()
        self.env = mock.patch.dict(os.environ, {"DELFI_HOME": str(self.tmp / "home"),
                                                "CLAUDE_PROJECT_DIR": str(self.project)})
        self.env.start()
        self.old_cwd = os.getcwd()
        os.chdir(self.project)
        self.sid = "sess-1"
        self.n = 0

    def tearDown(self):
        os.chdir(self.old_cwd)
        self.env.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def hook(self, name, **payload):
        payload.setdefault("session_id", self.sid)
        payload.setdefault("cwd", str(self.project))
        return getattr(hooks, name)(payload)

    def cli(self, *argv):
        # The agent's Bash tool does not carry CLAUDE_PROJECT_DIR.
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CLAUDE_PROJECT_DIR", None)
            buf = io.StringIO()
            with redirect_stdout(buf):
                code = cli.main(list(argv))
            os.environ["CLAUDE_PROJECT_DIR"] = str(self.project)
        return code, buf.getvalue()

    def tool_id(self):
        self.n += 1
        return f"toolu_{self.n:04d}"

    @staticmethod
    def denied(out):
        return bool(out) and out["hookSpecificOutput"].get("permissionDecision") == "deny"


class EndToEndTests(Sandbox):
    def test_full_turn(self):
        ctx = self.hook("session_start", source="startup", model="claude-opus-5-5")
        self.assertIn("bin/delfi\" bet task", ctx["hookSpecificOutput"]["additionalContext"])
        self.hook("user_prompt_submit", prompt="Aggiungi un filtro per data nella lista appuntamenti")

        target = self.project / "AppointmentsController.vb"
        edit = {"file_path": str(target), "content": "Public Function Filter(d As Date) As List(Of Appt)\r\n"
                                                    "    Return repo.Where(Function(a) a.Day = d).ToList()\r\n"
                                                    "End Function\r\n"}
        # 1. Editing without a task bet is blocked.
        self.assertTrue(self.denied(self.hook("pre_tool_use", tool_name="Write", tool_input=edit,
                                              tool_use_id=self.tool_id())))
        code, out = self.cli("bet", "task", "0.75", "date filter on the appointments list")
        self.assertEqual(code, 0, out)
        self.assertIsNone(self.hook("pre_tool_use", tool_name="Write", tool_input=edit, tool_use_id=self.tool_id()))
        target.write_text(edit["content"], encoding="utf-8")
        self.hook("post_tool_use", tool_name="Write", tool_input=edit, tool_use_id=self.tool_id(),
                  tool_response={"filePath": str(target), "type": "create"})

        # 2. A build without a command bet is blocked; with one it binds and is settled by the exit code.
        build = {"command": "msbuild Portal.sln /p:Configuration=Debug"}
        tid = self.tool_id()
        self.assertTrue(self.denied(self.hook("pre_tool_use", tool_name="Bash", tool_input=build, tool_use_id=tid)))
        self.cli("bet", "command", "85%", "solution builds")
        tid = self.tool_id()
        self.assertIsNone(self.hook("pre_tool_use", tool_name="Bash", tool_input=build, tool_use_id=tid))
        self.hook("post_tool_use_failure", tool_name="Bash", tool_input=build, tool_use_id=tid,
                  error="Exit code 1\nerror BC30311: Value of type 'Date?' cannot be converted")
        tid = self.tool_id()
        self.assertTrue(self.denied(self.hook("pre_tool_use", tool_name="Bash", tool_input=build, tool_use_id=tid)))
        self.cli("bet", "command", "0.9", "builds after the Nullable fix")
        tid = self.tool_id()
        self.hook("pre_tool_use", tool_name="Bash", tool_input=build, tool_use_id=tid)
        self.hook("post_tool_use", tool_name="Bash", tool_input=build, tool_use_id=tid,
                  tool_response={"stdout": "Build succeeded.", "stderr": "", "interrupted": False})

        # 3. Stopping after edits without a behaviour bet is blocked once.
        stop = self.hook("stop", last_assistant_message="Fatto.", stop_hook_active=False)
        self.assertEqual(stop["decision"], "block")
        self.assertIn("behavior", stop["reason"])
        self.cli("bet", "behavior", "0.85", "filter for 12/01 returns the same 14 rows as a direct SELECT")
        check = {"command": "python check_filter.py --date 2027-01-12"}
        tid = self.tool_id()
        self.assertIsNone(self.hook("pre_tool_use", tool_name="Bash", tool_input=check, tool_use_id=tid))
        self.hook("post_tool_use", tool_name="Bash", tool_input=check, tool_use_id=tid,
                  tool_response={"stdout": "14 == 14", "stderr": "", "interrupted": False})

        # 4. Then the summary block is requested, with the task probability hidden.
        stop = self.hook("stop", last_assistant_message="Fatto, il filtro funziona.", stop_hook_active=True)
        self.assertEqual(stop["decision"], "block")
        self.assertIn("── delfi ──", stop["reason"])
        self.assertIn("probability hidden", stop["reason"])
        self.assertNotIn("75%", stop["reason"])
        self.assertIn("✗ lost", stop["reason"])
        self.assertIn("✓ won", stop["reason"])
        summary = stop["reason"].split("\n\n", 1)[1]
        self.assertIsNone(self.hook("stop", last_assistant_message="Fatto.\n```\n" + summary + "\n```",
                                    stop_hook_active=True))

        # 5. The user's reply settles the task bet and reveals the probability.
        ctx = self.hook("user_prompt_submit", prompt="il formato data deve essere gg/mm/aaaa")
        self.assertIn("lost [correction]", ctx["hookSpecificOutput"]["additionalContext"])
        self.assertIn("75%", ctx["hookSpecificOutput"]["additionalContext"])

        with db.connect() as conn:
            rows = {r["kind"] + str(r["id"]): dict(r) for r in conn.execute("SELECT * FROM bets")}
        task = next(r for r in rows.values() if r["kind"] == "task")
        self.assertEqual((task["status"], task["category"]), ("lost", "task:dotnet"))
        cmds = sorted((r["status"], r["category"]) for r in rows.values() if r["kind"] == "command")
        self.assertEqual(cmds, [("lost", "build:dotnet"), ("won", "build:dotnet")])
        beh = next(r for r in rows.values() if r["kind"] == "behavior")
        self.assertEqual((beh["status"], beh["category"]), ("won", "behavior:dotnet"))

        code, out = self.cli("report")
        self.assertIn("Your judgment", out)
        self.assertIn("build:dotnet", out)

        # 6. A wrong label can be voided by the user.
        code, out = self.cli("void")
        self.assertIn("now void", out)

    def test_new_request_voids_and_survival(self):
        self.hook("session_start", source="startup")
        self.hook("user_prompt_submit", prompt="refactor the date helpers")
        self.cli("bet", "task", "0.8", "refactored date helpers")
        f = self.project / "dates.php"
        body = "function parseDate($s) {\n    return DateTime::createFromFormat('d/m/Y', $s);\n}\n"
        self.hook("post_tool_use", tool_name="Write", tool_input={"file_path": str(f), "content": body},
                  tool_use_id=self.tool_id(), tool_response={})
        f.write_text(body.replace("\n", "\r\n"), encoding="utf-8")  # Windows line endings must not matter
        self.cli("bet", "behavior", "0.7", "dates parse on the server", "--deferred")
        self.hook("stop", last_assistant_message="── delfi ──", stop_hook_active=False)
        ctx = self.hook("user_prompt_submit", prompt="ora aggiungi anche l'export in excel")
        self.assertIn("void [new_request]", ctx["hookSpecificOutput"]["additionalContext"])

        with db.connect() as conn:
            task = conn.execute("SELECT * FROM bets WHERE kind='task'").fetchone()
            self.assertEqual(task["category"], "task:php")
            self.assertAlmostEqual(survival.survival_rate(conn, task["id"]), 1.0)
            f.write_text("function parseDate($s) {\n    return null;\n}\n", encoding="utf-8")
            self.assertAlmostEqual(survival.survival_rate(conn, task["id"]), 0.5)

    def test_sampling_and_read_only(self):
        self.hook("session_start", source="startup")
        self.hook("user_prompt_submit", prompt="check things")
        self.assertIsNone(self.hook("pre_tool_use", tool_name="Bash", tool_input={"command": "git status"},
                                    tool_use_id="x"))
        self.assertIsNone(self.hook("pre_tool_use", tool_name="Bash",
                                    tool_input={"command": "delfi bet command 0.8 \"x\""}, tool_use_id="y"))
        with mock.patch.object(hooks, "_sample_hit", return_value=True):
            out = self.hook("pre_tool_use", tool_name="Bash", tool_input={"command": "python seed.py"},
                            tool_use_id="z")
        self.assertTrue(self.denied(out))
        self.assertIn("randomly sampled", out["hookSpecificOutput"]["permissionDecisionReason"])

    def test_powershell_and_absolute_path(self):
        self.hook("session_start", source="startup")
        self.hook("user_prompt_submit", prompt="build it")
        with mock.patch.dict(os.environ, {"CLAUDE_PLUGIN_ROOT": "C:\\Users\\a\\.claude\\plugins\\delfi"}):
            ctx = self.hook("session_start", source="resume")
            out = self.hook("pre_tool_use", tool_name="PowerShell",
                            tool_input={"command": '& "C:\\VS\\MSBuild.exe" Portal.sln'}, tool_use_id="p1")
        path = '"C:/Users/a/.claude/plugins/delfi/bin/delfi"'
        self.assertIn(path + " bet task", ctx["hookSpecificOutput"]["additionalContext"])
        self.assertTrue(self.denied(out))
        self.assertIn(path + " bet command", out["hookSpecificOutput"]["permissionDecisionReason"])
        # The agent's own delfi call, by absolute path, is never intercepted.
        self.assertIsNone(self.hook("pre_tool_use", tool_name="Bash",
                                    tool_input={"command": path + ' bet command 0.8 "builds"'}, tool_use_id="p2"))
        self.cli("bet", "command", "0.8", "builds")
        self.assertIsNone(self.hook("pre_tool_use", tool_name="PowerShell",
                                    tool_input={"command": '& "C:\\VS\\MSBuild.exe" Portal.sln'}, tool_use_id="p3"))
        self.hook("post_tool_use_failure", tool_name="PowerShell", tool_use_id="p3", error="Exit code 1")
        with db.connect() as conn:
            bet = conn.execute("SELECT * FROM bets WHERE kind='command'").fetchone()
        self.assertEqual((bet["status"], bet["category"]), ("lost", "build:dotnet"))
        code, out = self.cli("status")
        self.assertIn("hooks: active", out)

    def test_disabled_project_is_silent(self):
        self.hook("session_start", source="startup")
        self.cli("off")
        self.assertIsNone(self.hook("session_start", source="startup"))
        self.assertIsNone(self.hook("pre_tool_use", tool_name="Bash", tool_input={"command": "dotnet build"},
                                    tool_use_id="a"))
        self.cli("on")
        self.assertTrue(self.denied(self.hook("pre_tool_use", tool_name="Bash",
                                              tool_input={"command": "dotnet build"}, tool_use_id="b")))

    def test_hook_runner_never_raises(self):
        with mock.patch.object(sys, "stdin", io.TextIOWrapper(io.BytesIO(b"{not json"))):
            self.assertEqual(hooks.run("stop"), 0)

    def test_export_is_sanitized(self):
        self.hook("session_start", source="startup")
        self.hook("user_prompt_submit", prompt="x")
        self.cli("bet", "task", "0.6", "secret customer name in claim")
        out_file = self.tmp / "export.jsonl"
        self.cli("export", "-o", str(out_file))
        text = out_file.read_text(encoding="utf-8")
        self.assertNotIn("secret", text)
        self.assertNotIn("portal", text.lower())
        rec = json.loads(text.splitlines()[0])
        self.assertTrue(rec["repo"].startswith("r-"))
        code, out = self.cli("merge", str(out_file), str(out_file))
        self.assertIn("1 bets from 2 files", out)


class JudgeTests(Sandbox):
    def turn_with_task(self, request, delivered, p="0.9"):
        self.hook("session_start", source="startup")
        self.hook("user_prompt_submit", prompt=request)
        self.cli("bet", "task", p, "hello.py prints today's date")
        self.hook("stop", last_assistant_message=delivered + "\n── delfi ──", stop_hook_active=False)

    def test_change_of_mind_is_not_a_correction(self):
        """The case found in the first real test: the user changed a format they had specified."""
        request = "Crea hello.py che stampa la data di oggi in formato gg/mm/aaaa e verifica che funzioni."
        delivered = "Ho creato hello.py: stampa la data nel formato gg/mm/aaaa. Verificato: 14/12/2026."
        reply = "il formato deve essere aaaa-mm-gg"
        self.turn_with_task(request, delivered)
        seen = {}

        def fake_ask(prompt):
            seen["prompt"] = prompt
            return ("new_request", "The user changed a format they had specified themselves.")

        with mock.patch.object(judge, "backend", return_value="claude-cli"), \
             mock.patch.object(judge, "ask", side_effect=fake_ask):
            ctx = self.hook("user_prompt_submit", prompt=reply)
            self.assertIn("provisional", ctx["hookSpecificOutput"]["additionalContext"])
            with db.connect() as conn:
                bet = conn.execute("SELECT * FROM bets WHERE kind='task'").fetchone()
            self.assertEqual((bet["status"], bet["label"]), ("lost", "correction"))  # keywords alone
            self.hook("judge_reply", prompt=reply)

        for text in (request, delivered, reply):
            self.assertIn(text, seen["prompt"])
        with db.connect() as conn:
            bet = conn.execute("SELECT * FROM bets WHERE kind='task'").fetchone()
            summary = hooks.summary_text(conn, self.sid, 3)
        self.assertEqual((bet["status"], bet["outcome"], bet["resolver"]), ("void", None, "judge"))
        self.assertEqual((bet["label"], bet["heuristic_label"]), ("new_request", "correction"))
        self.assertIn("changed a format", bet["judge_reason"])
        self.assertIn("void", summary)

    def test_bets_command_shows_verdicts_for_audit(self):
        request = "Crea hello.py che stampa la data in formato gg/mm/aaaa"
        self.turn_with_task(request, "Fatto: stampa 14/12/2026.")
        with mock.patch.object(judge, "backend", return_value="claude-cli"), \
             mock.patch.object(judge, "ask", return_value=("new_request", "User changed their own format.")):
            self.hook("user_prompt_submit", prompt="il formato deve essere aaaa-mm-gg")
            self.hook("judge_reply", prompt="il formato deve essere aaaa-mm-gg")
        self.cli("bet", "command", "0.8", "tests pass")

        code, out = self.cli("bets")
        self.assertEqual(code, 0)
        self.assertIn("new_request (keywords: correction)", out)
        self.assertIn("tests pass", out)
        self.assertLess(out.index("tests pass"), out.index("hello.py prints"))  # newest first

        with db.connect() as conn:
            task_id = conn.execute("SELECT id FROM bets WHERE kind='task'").fetchone()["id"]
        code, out = self.cli("bets", str(task_id))
        for text in (request, "il formato deve essere aaaa-mm-gg", "User changed their own format", "90%"):
            self.assertIn(text, out)
        self.assertIn("delivered  Fatto: stampa 14/12/2026.\n", out)  # summary block cut off

        code, out = self.cli("bets", "--disagree")
        self.assertIn("hello.py prints", out)
        self.assertNotIn("tests pass", out)
        code, out = self.cli("bets", "--kind", "command")
        self.assertNotIn("hello.py prints", out)
        code, out = self.cli("bets", "--sample", "5")
        self.assertIn("claim", out)
        code, out = self.cli("bets", "999")
        self.assertEqual(code, 1)

    def test_reply_verdict_is_shown_once(self):
        """Screenshot bug: the verdict of #5 was repeated at the end of the /delfi:bets turn."""
        self.turn_with_task("fai x", "Fatto x.")
        self.hook("user_prompt_submit", prompt="perfetto")           # settles the task bet
        stop = self.hook("stop", last_assistant_message="Ok.", stop_hook_active=False)
        self.assertIn("✓ won", stop["reason"])                        # shown at the end of this turn
        self.assertIsNone(self.hook("stop", last_assistant_message="Ok.\n── delfi ──\n#1 ...",
                                    stop_hook_active=True))
        self.hook("user_prompt_submit", prompt="/delfi:bets")         # next turn, no new bets
        self.assertIsNone(self.hook("stop", last_assistant_message="(table)", stop_hook_active=False))

    def test_judge_change_is_shown_again(self):
        self.turn_with_task("fai x in formato gg/mm", "Fatto x.")
        self.hook("user_prompt_submit", prompt="deve essere aaaa-mm")  # keywords: correction
        stop = self.hook("stop", last_assistant_message="Ok.", stop_hook_active=False)
        self.assertIn("✗ lost", stop["reason"])
        with mock.patch.object(judge, "backend", return_value="api"), \
             mock.patch.object(judge, "ask", return_value=("new_request", "Changed own requirement.")):
            self.hook("judge_reply", prompt="deve essere aaaa-mm")
        self.hook("user_prompt_submit", prompt="/delfi:status")
        stop = self.hook("stop", last_assistant_message="(status)", stop_hook_active=False)
        self.assertIn("void", stop["reason"])                          # the corrected verdict, once

    def test_profile_full_shows_what_the_agent_receives(self):
        self.hook("session_start", source="startup")
        code, out = self.cli("profile", "--full")
        self.assertIn("Exactly what the agent receives", out)
        self.assertIn("bet task <p>", out)
        self.assertIn("baseline", out)
        code, out = self.cli("profile")
        self.assertIn("not enough data yet", out)
        self.assertIn("does NOT receive this profile", out)

    def test_real_correction_stays_lost(self):
        self.turn_with_task("Stampa la data in formato gg/mm/aaaa", "Fatto: stampa 2026-12-14.")
        with mock.patch.object(judge, "backend", return_value="api"), \
             mock.patch.object(judge, "ask", return_value=("correction", "Format differs from the request.")):
            self.hook("user_prompt_submit", prompt="avevo chiesto gg/mm/aaaa")
            self.hook("judge_reply", prompt="avevo chiesto gg/mm/aaaa")
        with db.connect() as conn:
            bet = conn.execute("SELECT * FROM bets WHERE kind='task'").fetchone()
        self.assertEqual((bet["status"], bet["label"]), ("lost", "correction"))

    def test_no_model_keeps_heuristic_and_says_so(self):
        with mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": ""}), \
             mock.patch.object(judge.shutil, "which", return_value=None):
            os.environ.pop("ANTHROPIC_API_KEY", None)
            self.assertEqual(judge.backend(), "heuristic")
            self.turn_with_task("x", "y")
            self.hook("user_prompt_submit", prompt="perfetto")
            self.assertEqual(self.hook("judge_reply", prompt="perfetto"), None)
            code, out = self.cli("status")
        self.assertIn("keywords only", out)
        with db.connect() as conn:
            bet = conn.execute("SELECT * FROM bets WHERE kind='task'").fetchone()
        self.assertEqual((bet["status"], bet["resolver"]), ("won", "user-reply"))

    def test_parse_is_robust(self):
        self.assertEqual(judge.parse('```json\n{"label": "Accepted", "reason": "ok"}\n```'), ("accepted", "ok"))
        self.assertIsNone(judge.parse('{"label": "maybe"}'))
        self.assertIsNone(judge.parse("no json here"))

    @unittest.skipIf(os.name == "nt", "fake CLI is a POSIX script")
    def test_cli_backend_disables_hooks(self):
        fake = self.tmp / "claude"
        log = self.tmp / "claude.log"
        fake.write_text(
            "#!/bin/sh\n"
            f'echo "$@" > "{log}"\n'
            f'echo "DELFI_DISABLED=$DELFI_DISABLED" >> "{log}"\n'
            'for a in "$@"; do case "$prev" in --settings) cat "$a" >> ' + f'"{log}"' + ';; esac; prev="$a"; done\n'
            'cat > /dev/null\n'
            'echo \'{"label": "accepted", "reason": "approved"}\'\n', encoding="utf-8")
        fake.chmod(0o755)
        with mock.patch.dict(os.environ, {"DELFI_CLAUDE": str(fake)}):
            os.environ.pop("ANTHROPIC_API_KEY", None)
            self.assertEqual(judge.backend(), "claude-cli")
            self.assertEqual(judge.ask("prompt"), ("accepted", "approved"))
        text = log.read_text()
        self.assertIn("-p --model haiku --settings", text)
        self.assertIn("DELFI_DISABLED=1", text)
        self.assertIn('"disableAllHooks": true', text)

    def test_old_database_is_upgraded(self):
        import sqlite3
        from delfi import config as cfgmod
        path = cfgmod.db_path()
        conn = sqlite3.connect(path)
        conn.executescript("""
            CREATE TABLE sessions (session_id TEXT PRIMARY KEY, project TEXT NOT NULL, model TEXT,
              started_at REAL NOT NULL, last_activity REAL NOT NULL, turn INTEGER NOT NULL DEFAULT 0,
              edits_in_turn INTEGER NOT NULL DEFAULT 0, stop_blocks INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE bets (id INTEGER PRIMARY KEY AUTOINCREMENT, uid TEXT NOT NULL UNIQUE,
              created_at REAL NOT NULL, session_id TEXT, project TEXT NOT NULL, turn INTEGER,
              kind TEXT NOT NULL, category TEXT NOT NULL, claim TEXT NOT NULL, p REAL NOT NULL,
              sampled INTEGER NOT NULL DEFAULT 0, deferred INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL,
              tool_use_id TEXT, signature TEXT, resolver TEXT, label TEXT, reply_excerpt TEXT,
              resolved_at REAL, outcome INTEGER, survival_rate REAL, survival_at REAL, model TEXT, phase TEXT);
            INSERT INTO bets(uid, created_at, project, kind, category, claim, p, status)
              VALUES ('old1', 0, '/x', 'task', 'task:dotnet', 'legacy bet', 0.8, 'won');
        """)
        conn.commit()
        conn.close()
        with db.connect() as conn:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(bets)")}
            legacy = conn.execute("SELECT claim FROM bets WHERE uid='old1'").fetchone()
        self.assertTrue({"request", "delivered", "heuristic_label", "judge_reason"} <= cols)
        self.assertEqual(legacy["claim"], "legacy bet")


class SymlinkedProjectTests(Sandbox):
    """macOS: CLAUDE_PROJECT_DIR=/var/... while the shell's cwd is /private/var/...

    The hooks and the agent's shell must agree that they are in the same project.
    """

    def setUp(self):
        super().setUp()
        link = self.tmp / "link-to-portal"
        try:
            os.symlink(self.project, link, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks not available")
        os.environ["CLAUDE_PROJECT_DIR"] = str(link)
        self.link = link

    def hook(self, name, **payload):
        payload.setdefault("cwd", str(self.link))
        return super().hook(name, **payload)

    def cli(self, *argv):
        code, out = super().cli(*argv)
        os.environ["CLAUDE_PROJECT_DIR"] = str(self.link)
        return code, out

    def test_bet_from_real_path_is_seen_by_hooks_on_link(self):
        self.hook("session_start", source="startup")
        self.hook("user_prompt_submit", prompt="do it")
        edit = {"file_path": str(self.link / "a.py"), "content": "print('hello world')\n"}
        self.assertTrue(self.denied(self.hook("pre_tool_use", tool_name="Write", tool_input=edit, tool_use_id="1")))
        self.cli("bet", "task", "0.7", "hello")
        self.assertIsNone(self.hook("pre_tool_use", tool_name="Write", tool_input=edit, tool_use_id="2"))


class PathTests(unittest.TestCase):
    def test_norm_path_is_stable(self):
        self.assertEqual(norm_path("/tmp/x/../y/"), norm_path("/tmp/y"))


if __name__ == "__main__":
    unittest.main()
