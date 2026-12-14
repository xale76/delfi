"""Tests for delfi. Standard library only: python -m unittest discover -s tests"""

from __future__ import annotations

import io
import json
import os
import re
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

    def test_wrapped_commands(self):
        self.check('cmd /c "msbuild Visitami.Layers.sln /t:Rebuild"', "msbuild", "build", "dotnet")
        self.check("powershell -NoProfile -Command \"& 'C:\\VS\\MSBuild.exe' X.sln\"", "msbuild", "build", "dotnet")
        self.check('bash -lc "cd app && flutter test"', "flutter test", "test", "flutter")
        self.assertTrue(signatures.classify_command('echo "a && dotnet build"')["read_only"])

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
        self.no_model = mock.patch.object(judge, "backend", return_value="heuristic")
        self.no_model.start()

    def tearDown(self):
        mock.patch.stopall()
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
        self.assertIsNone(self.hook("user_prompt_submit", prompt="ora aggiungi anche l'export in excel"))

        with db.connect() as conn:
            task = conn.execute("SELECT * FROM bets WHERE kind='task'").fetchone()
            deferred = conn.execute("SELECT * FROM bets WHERE kind='behavior'").fetchone()
            self.assertEqual((task["status"], deferred["status"]), ("awaiting", "awaiting"))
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

    def test_chained_build_cannot_hide_its_exit_code(self):
        """Real command from the second test: the exit code was grep's, not MSBuild's."""
        self.hook("session_start", source="startup")
        self.hook("user_prompt_submit", prompt="rebuild")
        real = ('cd /c/developer/visitami/transform/gen && "/c/Program Files (x86)/Microsoft Visual Studio/2022/'
                'BuildTools/MSBuild/Current/Bin/MSBuild.exe" Visitami.Layers.sln -t:Rebuild -p:Configuration=Debug '
                '-m -nologo -v:m > "C:/tmp/build.log" 2>&1; echo "exit $?"; grep -c "error BC" "C:/tmp/build.log"')
        self.cli("bet", "command", "0.95", "Rebuild con 0 error BC")
        out = self.hook("pre_tool_use", tool_name="Bash", tool_input={"command": real}, tool_use_id="c1")
        self.assertTrue(self.denied(out))
        self.assertIn("on its own, without `;`", out["hookSpecificOutput"]["permissionDecisionReason"])
        alone = real.split(";")[0]                       # cd ... && MSBuild ... > log 2>&1
        self.assertIsNone(self.hook("pre_tool_use", tool_name="Bash", tool_input={"command": alone},
                                    tool_use_id="c2"))
        self.hook("post_tool_use", tool_name="Bash", tool_input={"command": alone}, tool_use_id="c2",
                  tool_response={"stdout": "", "stderr": "", "interrupted": False})
        with db.connect() as conn:
            bet = conn.execute("SELECT * FROM bets WHERE kind='command'").fetchone()
        self.assertEqual((bet["status"], bet["category"]), ("won", "build:dotnet"))
        # Pipes after a test command and `; echo $?` after a behaviour check are refused too.
        self.cli("bet", "command", "0.8", "tests pass")
        self.assertTrue(self.denied(self.hook("pre_tool_use", tool_name="Bash",
                                              tool_input={"command": "dotnet test 2>&1 | tail -20"},
                                              tool_use_id="c3")))
        self.cli("bet", "behavior", "0.8", "the check passes")
        self.assertTrue(self.denied(self.hook("pre_tool_use", tool_name="Bash",
                                              tool_input={"command": "python check.py; echo $?"},
                                              tool_use_id="c4")))
        self.assertEqual(signatures.masking_operators('echo "a; b | c" && dotnet build'), [])

    def test_command_bet_binds_to_the_next_command_whatever_it_is(self):
        """Fourth real test: #52-#58 bet on commands delfi did not consider critical, and never bound."""
        self.hook("session_start", source="startup")
        self.hook("user_prompt_submit", prompt="avvia il server e prova")
        self.cli("bet", "command", "0.7", "the server starts")
        self.cli("bet", "command", "0.8", "the server starts on port 8000")   # replaces the first
        self.assertIsNone(self.hook("pre_tool_use", tool_name="Bash", tool_input={"command": "git status"},
                                    tool_use_id="r0"))                         # read-only: not the bet's command
        self.assertIsNone(self.hook("pre_tool_use", tool_name="Bash",
                                    tool_input={"command": "python run_server.py --port 8000"}, tool_use_id="r1"))
        self.hook("post_tool_use", tool_name="Bash", tool_use_id="r1", tool_response={})
        with db.connect() as conn:
            rows = conn.execute("SELECT claim, status, label, category FROM bets ORDER BY id").fetchall()
        self.assertEqual([tuple(r) for r in rows], [
            ("the server starts", "void", "superseded", "command:pending"),
            ("the server starts on port 8000", "won", "exit 0", "run:python"),
        ])

    def test_expected_failure(self):
        """A test written before the fix must fail: betting on that failure must not count as lost."""
        self.hook("session_start", source="startup")
        self.hook("user_prompt_submit", prompt="scrivi il test che riproduce il bug, poi correggilo")
        code, out = self.cli("bet", "command", "0.9", "the new test fails before the fix", "--expect-fail")
        self.assertIn("90% that the command FAILS", out)
        self.hook("pre_tool_use", tool_name="Bash", tool_input={"command": "pytest tests/test_dates.py"},
                  tool_use_id="x1")
        self.hook("post_tool_use_failure", tool_name="Bash", tool_use_id="x1", error="Exit code 1\n1 failed")
        self.cli("bet", "command", "0.85", "the test passes after the fix")
        self.hook("pre_tool_use", tool_name="Bash", tool_input={"command": "pytest tests/test_dates.py"},
                  tool_use_id="x2")
        self.hook("post_tool_use", tool_name="Bash", tool_use_id="x2", tool_response={})
        self.cli("bet", "command", "0.6", "the old test still fails", "--expect-fail")
        self.hook("pre_tool_use", tool_name="Bash", tool_input={"command": "pytest tests/test_old.py"},
                  tool_use_id="x3")
        self.hook("post_tool_use", tool_name="Bash", tool_use_id="x3", tool_response={})
        with db.connect() as conn:
            rows = [tuple(r) for r in conn.execute(
                "SELECT status, outcome, category, label FROM bets WHERE kind='command' ORDER BY id")]
            summary = hooks.summary_text(conn, self.sid, 1)
        self.assertEqual(rows, [
            ("won", 1, "xfail-test:python", "Exit code 1 (failure was expected)"),
            ("won", 1, "test:python", "exit 0"),
            ("lost", 0, "xfail-test:python", "exit 0 (a failure was expected)"),
        ])
        self.assertIn("(90%, expects failure) ✓ won", summary)
        out_file = self.tmp / "x.jsonl"
        self.cli("export", "-o", str(out_file))
        labels = [json.loads(l)["label"] for l in out_file.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(labels, ["failed", "exit 0", "exit 0"])  # the commands' real exit status
        code, out = self.cli("bet", "task", "0.8", "x", "--expect-fail")
        self.assertEqual(code, 2)

    def test_expected_failure_from_transcript(self):
        log = self.tmp / "t.jsonl"
        log.write_text(json.dumps({"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "toolu_X", "is_error": True}]}}) + "\n", encoding="utf-8")
        self.hook("session_start", source="startup", transcript_path=str(log))
        self.hook("user_prompt_submit", prompt="red phase", transcript_path=str(log))
        self.cli("bet", "command", "0.8", "test fails first", "--expect-fail")
        self.hook("pre_tool_use", tool_name="Bash", tool_input={"command": "dotnet test"}, tool_use_id="toolu_X",
                  transcript_path=str(log))
        self.hook("stop", last_assistant_message="── delfi ──", stop_hook_active=False, transcript_path=str(log))
        with db.connect() as conn:
            bet = conn.execute("SELECT * FROM bets").fetchone()
        self.assertEqual((bet["status"], bet["category"]), ("won", "xfail-test:dotnet"))

    def test_transcript_settles_a_bet_whose_event_was_lost(self):
        log = self.tmp / "transcript.jsonl"
        log.write_text("", encoding="utf-8")
        self.hook("session_start", source="startup", transcript_path=str(log))
        self.hook("user_prompt_submit", prompt="rebuild", transcript_path=str(log))
        self.cli("bet", "command", "0.9", "solution builds")
        self.hook("pre_tool_use", tool_name="Bash", tool_input={"command": "msbuild X.sln"}, tool_use_id="toolu_A",
                  transcript_path=str(log))
        # No PostToolUse / PostToolUseFailure arrives. The transcript is not written yet either.
        self.hook("stop", last_assistant_message="── delfi ──", stop_hook_active=False, transcript_path=str(log))
        with db.connect() as conn:
            self.assertEqual(conn.execute("SELECT status FROM bets").fetchone()["status"], "bound")
        # Later the transcript holds the result: an error.
        line = {"type": "user", "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "toolu_A", "is_error": True, "content": "Exit code 1"}]}}
        log.write_text(json.dumps(line) + "\n", encoding="utf-8")
        self.hook("user_prompt_submit", prompt="next", transcript_path=str(log))
        with db.connect() as conn:
            bet = conn.execute("SELECT * FROM bets").fetchone()
        self.assertEqual((bet["status"], bet["label"]), ("lost", "failed (transcript)"))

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

    def use_model(self, decide):
        """Judge available. `decide(work_block, message, prompt)` plays the model for each piece of work.

        The fake follows the real contract: ONE call per message, a verdict per bet id.
        """
        self.no_model.stop()
        self.model_calls = 0

        def fake_ask(prompt, ids, raw=None):
            self.model_calls += 1
            works = prompt.split("PIECES OF WORK AWAITING THE USER'S VERDICT:", 1)[1].split("THE USER'S MESSAGE:")[0]
            message = prompt.split("THE USER'S MESSAGE:", 1)[1].split("For EACH piece", 1)[0]
            out = {}
            for block in re.split(r"\n(?=\[#\d+\])", works.strip()):
                m = re.match(r"\[#(\d+)\]", block)
                if m and int(m.group(1)) in ids:
                    verdict = decide(block, message, prompt)
                    if verdict:
                        out[int(m.group(1))] = verdict
            return out

        mock.patch.object(judge, "backend", return_value="claude-cli").start()
        mock.patch.object(judge, "ask", side_effect=fake_ask).start()

    def bet_of(self, claim_part):
        with db.connect() as conn:
            return conn.execute("SELECT * FROM bets WHERE claim LIKE ?", (f"%{claim_part}%",)).fetchone()

    def work(self, request, claim, delivered, p="0.8"):
        self.hook("user_prompt_submit", prompt=request)
        if hasattr(self, "model_calls"):
            self.hook("judge_reply", prompt=request)  # the background judge runs during the turn
        self.cli("bet", "task", p, claim)
        self.hook("stop", last_assistant_message=delivered + "\n── delfi ──", stop_hook_active=False)

    def test_change_of_mind_is_not_a_correction(self):
        """First real test: the user changed a format they had specified themselves."""
        request = "Crea hello.py che stampa la data di oggi in formato gg/mm/aaaa e verifica che funzioni."
        delivered = "Ho creato hello.py: stampa la data nel formato gg/mm/aaaa. Verificato: 14/12/2026."
        reply = "il formato deve essere aaaa-mm-gg"
        seen = {}

        def decide(block, message, prompt):
            seen["prompt"] = prompt
            return ("new_request", "The user changed a format they had specified themselves.")

        self.hook("session_start", source="startup")
        self.use_model(decide)
        self.work(request, "hello.py prints today's date", delivered)
        ctx = self.hook("user_prompt_submit", prompt=reply)
        self.assertIn("independent judge", ctx["hookSpecificOutput"]["additionalContext"])
        bet = self.bet_of("hello.py")
        self.assertEqual((bet["status"], bet["pending_reply"], bet["heuristic_label"]), ("awaiting", 1, "correction"))
        self.hook("judge_reply", prompt=reply)
        for text in (request, delivered, reply):
            self.assertIn(text, seen["prompt"])
        bet = self.bet_of("hello.py")
        self.assertEqual((bet["status"], bet["outcome"], bet["resolver"]), ("void", None, "judge"))
        self.assertEqual((bet["label"], bet["heuristic_label"]), ("new_request", "correction"))

    def test_interleaved_work_verified_later(self):
        """Second real test: A, then B, then "A is ok" after testing A on the server; B still untested."""
        def decide(judged, message, prompt):
            about_a = "mittente" in message
            is_a = "Da/SMTP" in judged
            if "log delle email senza oggetto" in message:      # starting B is no verdict on A
                return ("unrelated", "Asks for different work.")
            if about_a and is_a:
                return ("accepted", "The user says the sender row works.")
            return ("unrelated", "The message is about another piece of work.")

        self.hook("session_start", source="startup")
        self.use_model(decide)
        self.work("Aggiungi la riga Da/SMTP nel dettaglio email di stato invii", "riga Da/SMTP nel dettaglio",
                  "Ho aggiunto la riga Da/SMTP. Zip 1105 pronto per il server.")
        b_request = "Ora scrivi il log delle email senza oggetto in devDebug"
        self.hook("user_prompt_submit", prompt=b_request)
        self.hook("judge_reply", prompt=b_request)
        self.assertEqual(self.bet_of("Da/SMTP")["status"], "awaiting")      # A not voided by B's request
        self.cli("bet", "task", "0.8", "log email senza oggetto")
        self.cli("bet", "behavior", "0.85", "sul server il log viene scritto", "--deferred")
        self.hook("stop", last_assistant_message="Fatto, zip 1114.\n── delfi ──", stop_hook_active=False)

        verdict = "allora, modifica dell'email di dettaglio che mostra pure mittente etc è ok"
        self.hook("user_prompt_submit", prompt=verdict)
        self.hook("judge_reply", prompt=verdict)
        self.assertEqual(self.bet_of("Da/SMTP")["status"], "won")
        self.assertEqual(self.bet_of("log email senza oggetto")["status"], "awaiting")   # B: not yet tested
        self.assertEqual(self.bet_of("sul server il log")["status"], "awaiting")
        stop = self.hook("stop", last_assistant_message="Segnato come applicato.", stop_hook_active=False)
        self.assertIn("riga Da/SMTP nel dettaglio  (80%) ✓ won", stop["reason"])

    def test_verdict_appears_in_the_same_reply(self):
        """Third real test: "ok a posto" was judged after the reply had already ended."""
        import threading
        import time as _time
        self.hook("session_start", source="startup")
        self.use_model(lambda *a: ("accepted", "The user says it is fine."))
        self.work("sposta il controllo oggetto vuoto", "controllo oggetto vuoto", "Fatto, zip 1131.")
        self.hook("user_prompt_submit", prompt="ok a posto")
        late = threading.Thread(target=lambda: (_time.sleep(1.0), self.hook("judge_reply", prompt="ok a posto")))
        late.start()
        started = _time.time()
        stop = self.hook("stop", last_assistant_message="Segnato lo zip 1131 come applicato.",
                         stop_hook_active=False)
        late.join()
        self.assertLess(_time.time() - started, 10)
        self.assertIn("controllo oggetto vuoto  (80%) ✓ won", stop["reason"])

    def test_one_message_settles_several_bets_in_one_call(self):
        """Fourth real test: "ok per tutte le cose fatte oggi" with many bets awaiting."""
        self.hook("session_start", source="startup")
        self.use_model(lambda *a: ("accepted", "The user approves everything done today."))
        for i in range(5):
            self.work(f"richiesta {i}", f"lavoro {i}", f"Fatto il lavoro {i}.")
        verdict = "ok per me questa versione è ok per tutte le cose fatte oggi"
        self.model_calls = 0
        self.hook("user_prompt_submit", prompt=verdict)
        self.hook("judge_reply", prompt=verdict)
        self.assertEqual(self.model_calls, 1)
        for i in range(5):
            self.assertEqual(self.bet_of(f"lavoro {i}")["status"], "won")
        stop = self.hook("stop", last_assistant_message="Bene.", stop_hook_active=False)
        for i in range(5):
            self.assertIn(f"lavoro {i}  (80%) ✓ won", stop["reason"])

    def test_message_while_working_keeps_the_same_task_bet(self):
        """Fourth real test: #49 and #50 were duplicates of #51, left open forever."""
        self.hook("session_start", source="startup")
        self.hook("user_prompt_submit", prompt="rifai il grafico")
        self.cli("bet", "task", "0.8", "grafico rifatto")
        f = self.project / "chart.py"
        edit = {"file_path": str(f), "content": "draw_chart(points, single_day_note=True)\n"}
        self.assertIsNone(self.hook("pre_tool_use", tool_name="Write", tool_input=edit, tool_use_id="w1"))
        # The user writes while the agent is still working: a new turn, not new work.
        self.hook("user_prompt_submit", prompt="ah, metti anche la legenda")
        self.assertIsNone(self.hook("pre_tool_use", tool_name="Write", tool_input=edit, tool_use_id="w2"))
        code, out = self.cli("bet", "task", "0.8", "grafico con legenda")
        self.assertIn("already open", out)
        self.hook("stop", last_assistant_message="Fatto il grafico con la legenda.\n── delfi ──",
                  stop_hook_active=False)
        with db.connect() as conn:
            tasks = conn.execute("SELECT * FROM bets WHERE kind='task'").fetchall()
        self.assertEqual([(t["claim"], t["status"]) for t in tasks], [("grafico rifatto", "awaiting")])
        self.assertIn("legenda", tasks[0]["delivered"])

    def test_ambiguous_message_asks_which_work(self):
        def decide(judged, message, prompt):
            if message.strip().startswith("<<<ok>>>"):
                return ("ambiguous", "Two pieces of work are open.")
            if "il primo" in message and "ambiguous message about it" in judged:
                return ("accepted", "Answer to the clarification.") if "filtro data" in judged else \
                       ("unrelated", "Not this one.")
            return ("unrelated", "-")

        self.hook("session_start", source="startup")
        self.use_model(decide)
        self.work("aggiungi il filtro data", "filtro data", "Fatto il filtro data.")
        self.hook("user_prompt_submit", prompt="ora l'export excel")
        self.hook("judge_reply", prompt="ora l'export excel")
        self.cli("bet", "task", "0.7", "export excel")
        self.hook("stop", last_assistant_message="Fatto l'export.\n── delfi ──", stop_hook_active=False)

        self.hook("user_prompt_submit", prompt="ok")
        self.hook("judge_reply", prompt="ok")
        self.assertEqual(self.bet_of("filtro data")["status"], "awaiting")
        stop = self.hook("stop", last_assistant_message="Bene.", stop_hook_active=False)
        self.assertIn('Your message "ok" may be a verdict on', stop["reason"])
        self.assertIn("Which work did you mean?", stop["reason"])
        # Asked once only.
        self.hook("user_prompt_submit", prompt="/delfi:status")
        self.assertIsNone(self.hook("stop", last_assistant_message="(status)", stop_hook_active=False))

        self.hook("user_prompt_submit", prompt="il primo")
        self.hook("judge_reply", prompt="il primo")
        self.assertEqual(self.bet_of("filtro data")["status"], "won")
        self.assertEqual(self.bet_of("export excel")["status"], "awaiting")

    def test_bets_command_shows_verdicts_for_audit(self):
        request = "Crea hello.py che stampa la data in formato gg/mm/aaaa"
        self.turn_with_task(request, "Fatto: stampa 14/12/2026.")
        self.use_model(lambda *a: ("new_request", "User changed their own format."))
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
        self.use_model(lambda *a: ("correction", "Format differs from the request."))
        self.hook("user_prompt_submit", prompt="avevo chiesto gg/mm/aaaa")
        self.hook("judge_reply", prompt="avevo chiesto gg/mm/aaaa")
        with db.connect() as conn:
            bet = conn.execute("SELECT * FROM bets WHERE kind='task'").fetchone()
        self.assertEqual((bet["status"], bet["label"]), ("lost", "correction"))

    def test_no_model_keeps_heuristic_and_says_so(self):
        self.no_model.stop()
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

    def test_unreadable_answer_is_logged_not_swallowed(self):
        self.hook("session_start", source="startup")
        self.no_model.stop()
        mock.patch.object(judge, "backend", return_value="claude-cli").start()
        mock.patch.object(judge, "_ask_cli", return_value="Invalid API key · Please run /login").start()
        self.work("fai x", "x fatto", "Fatto x.")
        self.hook("user_prompt_submit", prompt="ok a posto")
        self.hook("judge_reply", prompt="ok a posto")
        bet = self.bet_of("x fatto")
        self.assertEqual((bet["status"], bet["pending_reply"]), ("awaiting", 0))
        self.assertIn("judge gave no verdict", bet["judge_log"])
        from delfi import config as cfgmod
        log = cfgmod.judge_log_path().read_text(encoding="utf-8")
        self.assertIn("NO VERDICT", log)
        self.assertIn("judge backend=claude-cli", log)
        code, out = self.cli("bets", str(bet["id"]))
        self.assertIn("judge log", out)

    @unittest.skipIf(os.name == "nt", "fake CLI is a POSIX script")
    def test_doctor_shows_raw_output(self):
        self.no_model.stop()
        fake = self.tmp / "claude"
        fake.write_text("#!/bin/sh\ncat > /dev/null\necho 'Please run /login' >&2\nexit 1\n", encoding="utf-8")
        fake.chmod(0o755)
        with mock.patch.dict(os.environ, {"DELFI_CLAUDE": str(fake)}):
            os.environ.pop("ANTHROPIC_API_KEY", None)
            code, out = self.cli("doctor")
        self.assertEqual(code, 1)
        self.assertIn("exit code:   1", out)
        self.assertIn("Please run /login", out)
        self.assertIn("PROBLEM", out)

    def test_parse_is_robust(self):
        batch = '```json\n{"verdicts": [{"id": 3, "label": "Accepted", "reason": "ok"},' \
                ' {"id": "#4", "label": "ambiguous", "reason": "two open"}, {"id": 9, "label": "accepted"}]}\n```'
        self.assertEqual(judge.parse(batch, [3, 4]), {3: ("accepted", "ok"), 4: ("ambiguous", "two open")})
        self.assertEqual(judge.parse('{"label": "unclear", "reason": "-"}', [7]), {7: ("unrelated", "-")})
        self.assertEqual(judge.parse('{"verdicts": [{"id": 3, "label": "maybe"}]}', [3]), {})
        self.assertEqual(judge.parse("no json here", [3]), {})

    @unittest.skipIf(os.name == "nt", "fake CLI is a POSIX script")
    def test_cli_backend_disables_hooks(self):
        self.no_model.stop()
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
            self.assertEqual(judge.ask("prompt", [5]), {5: ("accepted", "approved")})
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
