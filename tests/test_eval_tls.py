"""Eval database server verification and local fallback, without a database."""

import contextlib
import importlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import ringer
from ringer import (
    EvalConfig,
    EvalLogger,
    EvalServerHostMismatch,
    EvalServerUnverified,
    EvalServerWithoutTls,
    PostgresEvalConfig,
    load_eval_config,
)


STAND_IN = '''
calls = []
executions = []
failure = None
execute_failure = None


class Connection:
    def execute(self, sql, params):
        if execute_failure is not None:
            raise execute_failure
        executions.append((sql, params))

    def close(self):
        pass


def connect(*args, **kwargs):
    calls.append((args, kwargs))
    if failure is not None:
        raise failure
    return Connection()
'''

CREDS = {
    "SUPABASE_DB_HOST": "db.example.test",
    "SUPABASE_DB_PORT": "6543",
    "SUPABASE_DB_USER": "test-user",
    "SUPABASE_DB_PASSWORD": "test-password",
    "SUPABASE_DB_NAME": "test-db",
}

BASE_CALL = {
    "host": "db.example.test",
    "port": 6543,
    "user": "test-user",
    "password": "test-password",
    "dbname": "test-db",
    "autocommit": True,
    "connect_timeout": 5,
    "gssencmode": "disable",
}

# Real messages from the libpq 18 that psycopg[binary] 3.3.11 bundles, captured against
# Postgres 17 containers and stand-in servers, with the port, user, database and paths changed.
VERIFY_FAILURES = (
    'connection failed: connection to server at "127.0.0.1", port 5432 failed: '
    "SSL error: certificate verify failed",
    'connection failed: connection to server at "127.0.0.1", port 5432 failed: '
    "could not get server's host name from server certificate",
    'connection failed: connection to server at "127.0.0.1", port 5432 failed: '
    'root certificate file "/certs/nope.crt" does not exist\nEither provide the file, use the '
    "system's trusted roots with sslrootcert=system, or change sslmode to disable server "
    "certificate verification.",
    'connection failed: connection to server at "127.0.0.1", port 5432 failed: '
    'could not read root certificate file "/certs/garbage.crt": no certificate or crl found',
    'connection failed: connection to server at "127.0.0.1", port 5432 failed: '
    "SSL certificate's name contains embedded null",
)

# Each with the host name the certificate names, which the stop message quotes.
HOST_MISMATCH_FAILURES = (
    ('connection failed: connection to server at "127.0.0.1", port 5432 failed: '
     'server certificate for "wrong.example" does not match host name "localhost"', "wrong.example"),
    ('connection failed: connection to server at "127.0.0.1", port 5432 failed: '
     'server certificate for "localhost" (and 1 other name) does not match host name "127.0.0.1"',
     "localhost"),
)

NO_TLS_FAILURE = (
    'connection failed: connection to server at "127.0.0.1", port 5432 failed: '
    "server does not support SSL, but SSL was required"
)

# Errors a server sends after it was verified (including a rejected client
# certificate), failures before any TLS, a dropped handshake and a service that is
# not Postgres: none is a verification failure, so each keeps the JSONL fallback.
OTHER_FAILURES = (
    'connection failed: connection to server at "127.0.0.1", port 5432 failed: Connection refused'
    "\n\tIs the server running on that host and accepting TCP/IP connections?",
    'connection failed: connection to server at "127.0.0.1", port 5432 failed: '
    'FATAL:  password authentication failed for user "test-user"',
    'connection failed: connection to server at "127.0.0.1", port 5432 failed: '
    'FATAL:  no pg_hba.conf entry for host "172.17.0.1", user "test-user", database "test-db", '
    "SSL encryption",
    'connection failed: connection to server at "127.0.0.1", port 5432 failed: '
    "FATAL:  connection requires a valid client certificate",
    'connection failed: connection to server at "127.0.0.1", port 5432 failed: '
    "SSL error: tlsv1 alert unknown ca",
    'connection failed: connection to server at "127.0.0.1", port 5432 failed: '
    "SSL error: unexpected eof while reading",
    'connection failed: connection to server at "127.0.0.1", port 5432 failed: '
    "SSL error: wrong version number",
)


class StandInPsycopg(unittest.TestCase):
    """Puts a recording psycopg on the import path and a known system CA bundle in ssl."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        stand = self.root / "stand"
        stand.mkdir()
        (stand / "psycopg.py").write_text(STAND_IN, encoding="utf-8")
        modules = patch.dict(sys.modules)
        modules.start()
        self.addCleanup(modules.stop)
        sys.modules.pop("psycopg", None)
        search_path = patch.object(sys, "path", [str(stand), *sys.path])
        search_path.start()
        self.addCleanup(search_path.stop)
        self.psycopg = importlib.import_module("psycopg")
        self.assertEqual(Path(self.psycopg.__file__), stand / "psycopg.py")
        self.system_bundle = self.root / "system-ca-bundle.crt"
        self.system_bundle.write_text("system bundle", encoding="utf-8")
        self.set_system_bundle(str(self.system_bundle))

    def set_system_bundle(self, cafile):
        bundle = patch.object(
            ringer.ssl, "get_default_verify_paths", return_value=types.SimpleNamespace(cafile=cafile)
        )
        bundle.start()
        self.addCleanup(bundle.stop)

    def write_env_file(self, folder, overrides=None):
        creds = dict(CREDS)
        creds.update(overrides or {})
        env_file = folder / "db.env"
        env_file.write_text(
            "".join(f"{key}={value}\n" for key, value in creds.items() if value is not None),
            encoding="utf-8",
        )
        return env_file


class EvalTLSTests(StandInPsycopg):
    def setUp(self):
        super().setUp()
        self.row = {"run_id": "tls-test", "verdict": "PASS", "notes": "test row"}
        self.case_count = 0

    def new_case(self, kind="file", overrides=None, failure=None):
        self.case_count += 1
        case = self.root / str(self.case_count)
        case.mkdir()
        cert = case / "root-ca.crt"
        if kind in {"symlink", "dangling", "fifo"} and os.name == "nt":
            # Windows has no mkfifo, and symlinks need a privilege CI lacks.
            self.skipTest(f"{kind} certificate fixture is POSIX-only")
        if kind == "file":
            cert.write_text("test root certificate", encoding="utf-8")
        elif kind == "symlink":
            target = case / "real-ca.crt"
            target.write_text("test root certificate", encoding="utf-8")
            cert.symlink_to(target.name)
        elif kind == "directory":
            cert.mkdir()
        elif kind == "dangling":
            cert.symlink_to("absent.crt")
        elif kind == "fifo":
            os.mkfifo(cert)
        elif kind != "missing":
            self.fail(f"unknown certificate fixture: {kind}")
        env_file = self.write_env_file(case, {"SUPABASE_DB_SSLROOTCERT": str(cert), **(overrides or {})})
        self.psycopg.calls.clear()
        self.psycopg.executions.clear()
        self.psycopg.failure = failure
        self.psycopg.execute_failure = None
        return case, str(cert), env_file

    def open_logger(self, case, env_file, verify_server=True, backend="postgres"):
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            logger = EvalLogger(EvalConfig(
                backend=backend, jsonl_path=case / "out" / "eval.jsonl",
                postgres=PostgresEvalConfig(env_file=env_file, verify_server=verify_server),
            ))
        return logger, stderr.getvalue()

    def log_rows(self, logger, case, rows):
        calls_at_open = list(self.psycopg.calls)
        stderr = io.StringIO()
        try:
            with contextlib.redirect_stderr(stderr):
                for row in rows:
                    logger.log_attempt(row)
        finally:
            logger.close()
        self.assertEqual(self.psycopg.calls, calls_at_open, "logging must not reconnect")
        output = case / "out" / "eval.jsonl"
        lines = output.read_text().splitlines() if output.exists() else []
        return [json.loads(line) for line in lines], stderr.getvalue()

    def run_case(self, kind="file", overrides=None, failure=None, verify_server=True):
        case, cert, env_file = self.new_case(kind, overrides, failure)
        logger, open_stderr = self.open_logger(case, env_file, verify_server)
        rows, log_stderr = self.log_rows(logger, case, [self.row])
        return cert, rows, open_stderr + log_stderr

    def stopped_case(self, kind="file", overrides=None, failure=None, stop=EvalServerUnverified):
        case, cert, env_file = self.new_case(kind, overrides, failure)
        with self.assertRaises(stop) as stopped:
            self.open_logger(case, env_file)
        self.assertFalse((case / "out").exists(), "a stopped run writes no eval row")
        return cert, env_file, str(stopped.exception)

    def assert_verified_call(self, root_cert):
        self.assertEqual(self.psycopg.calls, [((), {
            **BASE_CALL, "sslmode": "verify-full", "sslrootcert": root_cert,
        })])

    def assert_fallback(self, rows, reason):
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["log_sink"], "jsonl")
        self.assertEqual(rows[0]["fallback_reason"], reason)
        self.assertEqual({key: rows[0][key] for key in self.row}, self.row)
        self.assertEqual(self.psycopg.executions, [])

    def test_configured_certificate_verifies_the_server_ahead_of_the_system_bundle(self):
        for kind in ("file", "symlink"):
            with self.subTest(kind=kind):
                cert, rows, stderr = self.run_case(kind)
                self.assert_verified_call(cert)
                self.assertEqual(rows, [])
                self.assertEqual(stderr, "")
                self.assertEqual(len(self.psycopg.executions), 1)
                self.assertEqual(self.psycopg.executions[0][1], self.row)

    def test_without_a_configured_file_the_system_bundle_python_reports_verifies_the_server(self):
        for value in (None, ""):
            with self.subTest(value=value):
                _, rows, stderr = self.run_case(overrides={"SUPABASE_DB_SSLROOTCERT": value})
                self.assert_verified_call(str(self.system_bundle))
                self.assertEqual(rows, [])
                self.assertEqual(stderr, "")

    def test_configured_certificate_path_expands_the_home_folder(self):
        case, _, env_file = self.new_case()
        home = case / "home"
        home.mkdir()
        (home / "root-ca.crt").write_text("test root certificate", encoding="utf-8")
        env_file.write_text(env_file.read_text().replace(
            str(case / "root-ca.crt"), "~/root-ca.crt"), encoding="utf-8")
        # Windows expands ~ from USERPROFILE, POSIX from HOME.
        with patch.dict(os.environ, {"HOME": str(home), "USERPROFILE": str(home)}):
            logger, stderr = self.open_logger(case, env_file)
        logger.close()
        self.assert_verified_call(str(home / "root-ca.crt"))
        self.assertEqual(stderr, "")

    def test_without_any_bundle_file_libpq_resolves_the_system_store(self):
        self.set_system_bundle(None)
        _, rows, _ = self.run_case(overrides={"SUPABASE_DB_SSLROOTCERT": None})
        self.assert_verified_call("system")
        self.assertEqual(rows, [])

    def test_env_file_cannot_weaken_connection_options(self):
        keys = (
            "SUPABASE_DB_SSLMODE", "PGSSLMODE", "SSLMODE", "sslmode",
            "DB_SSLMODE", "SUPABASE_SSLMODE", "SUPABASE_DB_REQUIRE_AUTH",
            "SUPABASE_DB_GSSENCMODE",
        )
        for value in ("disable", "require", "allow", "prefer"):
            with self.subTest(value=value):
                cert, rows, _ = self.run_case(overrides=dict.fromkeys(keys, value))
                self.assert_verified_call(cert)
                self.assertEqual(rows, [])

    def test_missing_keys_fall_back_to_jsonl_with_a_visible_warning(self):
        for cert_value in (None, "", "/nonexistent/root-ca.crt"):
            with self.subTest(cert_value=cert_value):
                _, rows, stderr = self.run_case(overrides={
                    "SUPABASE_DB_HOST": None,
                    "SUPABASE_DB_SSLROOTCERT": cert_value,
                })
                self.assertEqual(self.psycopg.calls, [])
                reason = "missing Supabase env keys: SUPABASE_DB_HOST"
                self.assert_fallback(rows, reason)
                self.assertIn("ringer.py: warning: eval rows go to ", stderr)
                self.assertIn(reason, stderr)

    def test_configured_certificate_that_is_not_a_file_stops_before_connecting(self):
        for kind in ("missing", "directory", "dangling", "fifo"):
            with self.subTest(kind=kind):
                cert, _, message = self.stopped_case(kind)
                self.assertEqual(self.psycopg.calls, [])
                self.assertIn(f"root certificate file not found: {cert}", message)
                self.assertIn(f"Checked against: {cert}", message)

    def test_verification_failure_stops_with_the_reason_the_fix_and_the_opt_out(self):
        for failure in VERIFY_FAILURES:
            with self.subTest(failure=failure):
                _, env_file, message = self.stopped_case(
                    overrides={"SUPABASE_DB_SSLROOTCERT": None}, failure=RuntimeError(failure)
                )
                self.assert_verified_call(str(self.system_bundle))
                self.assertIn("could not be verified, so no worker was started", message)
                self.assertIn(f"Reason: {failure}", message)
                self.assertIn(f"Checked against: {self.system_bundle}", message)
                self.assertIn(f"{env_file}:\n    SUPABASE_DB_SSLROOTCERT=/path/to/root.crt", message)
                self.assertIn("[eval.postgres]", message)
                self.assertIn("    verify_server = false", message)

    def test_host_name_mismatch_stops_and_names_the_host_on_the_certificate(self):
        for failure, certificate_name in HOST_MISMATCH_FAILURES:
            with self.subTest(failure=failure):
                _, env_file, message = self.stopped_case(
                    failure=RuntimeError(failure), stop=EvalServerHostMismatch
                )
                self.assertIn("certificate does not match the host you configured", message)
                self.assertIn("so no worker was started", message)
                self.assertIn(f"Reason: {failure}", message)
                self.assertIn(
                    f"set SUPABASE_DB_HOST in {env_file} to a host name the server's certificate "
                    f'covers (it names "{certificate_name}").',
                    message,
                )
                self.assertNotIn("SUPABASE_DB_SSLROOTCERT", message)
                self.assertNotIn("verify_server", message)

    def test_host_name_mismatch_without_a_quoted_name_still_points_at_the_host_setting(self):
        # Not a captured message: a libpq that words the mismatch without quoting the name.
        failure = "server certificate does not match host name"
        _, env_file, message = self.stopped_case(failure=RuntimeError(failure), stop=EvalServerHostMismatch)
        self.assertIn(f"set SUPABASE_DB_HOST in {env_file} to a host name the server's certificate covers.", message)
        self.assertNotIn("it names", message)

    def test_verification_failure_against_libpq_system_store_names_the_system_store(self):
        self.set_system_bundle(None)
        _, _, message = self.stopped_case(
            overrides={"SUPABASE_DB_SSLROOTCERT": None}, failure=RuntimeError(VERIFY_FAILURES[0])
        )
        self.assertIn("Checked against: the system store", message)

    def test_other_connection_failures_keep_the_jsonl_fallback_with_a_visible_warning(self):
        for failure in OTHER_FAILURES:
            with self.subTest(failure=failure):
                cert, rows, stderr = self.run_case(failure=RuntimeError(failure))
                self.assert_verified_call(cert)
                self.assert_fallback(rows, f"Supabase connect failed: {failure}")
                self.assertIn(f"Supabase connect failed: {failure}", stderr)

    def test_opt_out_connects_encrypted_without_verifying_and_warns_on_every_run(self):
        for run in (1, 2):
            with self.subTest(run=run):
                _, rows, stderr = self.run_case(verify_server=False)
                self.assertEqual(self.psycopg.calls, [((), {
                    **BASE_CALL, "sslmode": "require", "require_auth": "scram-sha-256",
                })])
                self.assertEqual(rows, [])
                self.assertEqual(len(self.psycopg.executions), 1)
                self.assertEqual(stderr.count("ringer.py: warning: verify_server = false"), 1)
                self.assertIn("server is not verified", stderr)

    def test_server_without_tls_stops_without_suggesting_a_root_file_or_the_opt_out(self):
        case, _, env_file = self.new_case(
            overrides={"SUPABASE_DB_SSLROOTCERT": None}, failure=RuntimeError(NO_TLS_FAILURE)
        )
        with self.assertRaises(EvalServerWithoutTls) as stopped:
            self.open_logger(case, env_file)
        self.assertFalse((case / "out").exists(), "a stopped run writes no eval row")
        self.assert_verified_call(str(self.system_bundle))
        message = str(stopped.exception)
        self.assertIn("does not offer TLS", message)
        self.assertIn("will not send it the password in cleartext; no worker was started", message)
        self.assertIn(f"Reason: {NO_TLS_FAILURE}", message)
        self.assertIn("enable TLS on the Postgres server", message)
        self.assertIn('[eval] in your ringer config:\n    backend = "jsonl"', message)
        self.assertNotIn("SUPABASE_DB_SSLROOTCERT", message)
        self.assertNotIn("verify_server", message)

    def test_opt_out_falls_back_rather_than_stopping_on_a_tls_failure(self):
        mismatches = tuple(failure for failure, _ in HOST_MISMATCH_FAILURES)
        for failure in (*VERIFY_FAILURES, *mismatches, NO_TLS_FAILURE):
            with self.subTest(failure=failure):
                _, rows, _ = self.run_case(verify_server=False, failure=RuntimeError(failure))
                self.assert_fallback(rows, f"Supabase connect failed: {failure}")

    def test_dropped_connection_mid_run_warns_once_and_keeps_rows_in_jsonl(self):
        case, cert, env_file = self.new_case()
        logger, open_stderr = self.open_logger(case, env_file)
        self.assertEqual(open_stderr, "")
        logger.log_attempt(self.row)
        self.psycopg.execute_failure = RuntimeError("server closed the connection unexpectedly")
        later = [dict(self.row, run_id="tls-test-2"), dict(self.row, run_id="tls-test-3")]
        rows, stderr = self.log_rows(logger, case, later)
        self.assert_verified_call(cert)
        self.assertEqual([params for _, params in self.psycopg.executions], [self.row])
        reason = "Supabase insert failed: server closed the connection unexpectedly"
        self.assertEqual([row["run_id"] for row in rows], ["tls-test-2", "tls-test-3"])
        self.assertEqual({row["fallback_reason"] for row in rows}, {reason})
        self.assertEqual(stderr.count("ringer.py: warning:"), 1)
        self.assertIn(reason, stderr)

    def test_jsonl_backend_never_connects_or_warns_even_with_postgres_configured(self):
        for verify_server in (True, False):
            with self.subTest(verify_server=verify_server):
                case, _, env_file = self.new_case(failure=RuntimeError(VERIFY_FAILURES[0]))
                logger, open_stderr = self.open_logger(case, env_file, verify_server, backend="jsonl")
                rows, log_stderr = self.log_rows(logger, case, [self.row])
                self.assertEqual(self.psycopg.calls, [])
                self.assertEqual(open_stderr + log_stderr, "")
                self.assertEqual(rows[0]["fallback_reason"], None)


class VerifyServerConfigTests(unittest.TestCase):
    def load(self, postgres):
        return load_eval_config({"backend": "postgres", "postgres": postgres}, Path("/state"))

    def test_verify_server_defaults_to_true(self):
        self.assertTrue(self.load({"env_file": "/db.env"}).postgres.verify_server)

    def test_verify_server_false_is_the_opt_out(self):
        self.assertFalse(self.load({"env_file": "/db.env", "verify_server": False}).postgres.verify_server)

    def test_verify_server_rejects_truthy_stand_ins(self):
        for value in ("false", 0, "no"):
            with self.subTest(value=value):
                with self.assertRaisesRegex(ValueError, "verify_server must be true or false"):
                    self.load({"env_file": "/db.env", "verify_server": value})


class FailFastCommandTests(StandInPsycopg):
    """run and ask connect once, before the HUD, the catalog refresh or any worker."""

    def setUp(self):
        super().setUp()
        self.marker = self.root / "worker-started.txt"
        worker = self.root / "worker.py"
        worker.write_text(
            "from pathlib import Path\n"
            f"Path({str(self.marker)!r}).write_text('started')\n"
            "Path('answer.md').write_text('answer')\n",
            encoding="utf-8",
        )
        self.env_file = self.write_env_file(self.root)
        self.config = self.root / "config.toml"
        self.config.write_text("\n".join([
            f"state_dir = {json.dumps(str(self.root / 'state'))}",
            "[eval]",
            'backend = "postgres"',
            f"jsonl_path = {json.dumps(str(self.root / 'runs.jsonl'))}",
            "[eval.postgres]",
            f"env_file = {json.dumps(str(self.env_file))}",
            "[artifact]",
            "enabled = false",
            "[engines.mock]",
            f"bin = {json.dumps(sys.executable)}",
            f"args_template = [{json.dumps(str(worker))}, \"{{spec}}\"]",
            "sandbox_args = []",
            "full_access_args = []",
        ]), encoding="utf-8")
        self.workdir = self.root / "work"
        self.manifest = self.root / "manifest.json"
        self.manifest.write_text(json.dumps({
            "run_name": "eval-tls", "workdir": str(self.workdir), "worktrees": False,
            "tasks": [{"key": "only", "engine": "mock", "spec": "write the marker",
                       "check": "test -f answer.md"}],
        }), encoding="utf-8")
        self.psycopg.calls.clear()
        self.psycopg.executions.clear()
        self.psycopg.failure = None
        self.psycopg.execute_failure = None

    def run_main(self, args):
        home = self.root / "home"
        home.mkdir(exist_ok=True)
        stdout, stderr = io.StringIO(), io.StringIO()
        env = {**os.environ, "HOME": str(home), "RINGER_HOME": str(self.root / "ringer-home"),
               "RINGER_NO_SELF_UPDATE": "1", "RINGER_NO_CATALOG_REFRESH": "1", "RINGER_NO_HUD": "1"}
        with (
            patch.dict(os.environ, env, clear=True),
            patch.object(ringer, "ensure_hud_running") as hud,
            patch.object(ringer, "start_catalog_auto_refresh") as catalog,
            patch.object(ringer.Dashboard, "start", return_value=8787),
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            code = ringer.main(args)
        return code, stderr.getvalue(), hud, catalog

    def ask_args(self, request):
        # Each ask gets its own request folder: a second ask in one folder fails with
        # "File exists", a separate issue this file does not test.
        return ["ask", "a question", "--engine", "mock", "--config", str(self.config),
                "--workdir", str(self.root / request), "--identity", "tester"]

    def run_args(self, *extra):
        return ["run", str(self.manifest), "--config", str(self.config), "--identity", "tester", *extra]

    def test_unverified_server_stops_run_and_ask_before_the_hud_and_any_worker(self):
        stops = (
            (VERIFY_FAILURES[0], "could not be verified, so no worker was started"),
            (HOST_MISMATCH_FAILURES[0][0], "does not match the host you configured, so no worker was started"),
        )
        for number, (failure, said) in enumerate(stops):
            for args in (self.run_args(), self.ask_args(f"request-{number}")):
                with self.subTest(command=args[0], failure=failure):
                    self.psycopg.failure = RuntimeError(failure)
                    self.psycopg.calls.clear()
                    code, stderr, hud, catalog = self.run_main(args)
                    self.assertEqual(code, 2, stderr)
                    self.assertIn(said, stderr)
                    self.assertEqual(len(self.psycopg.calls), 1, "one attempt, never a weaker retry")
                    hud.assert_not_called()
                    catalog.assert_not_called()
                    self.assertFalse(self.marker.exists(), "no worker may start")
                    self.assertFalse((self.root / "runs.jsonl").exists())

    def test_verified_server_connects_once_and_receives_the_rows(self):
        code, stderr, hud, _ = self.run_main(self.run_args("--no-dashboard"))
        self.assertEqual(code, 0, stderr)
        self.assertTrue(self.marker.exists())
        self.assertEqual(len(self.psycopg.calls), 1)
        self.assertEqual(self.psycopg.calls[0][1]["sslmode"], "verify-full")
        self.assertEqual([params["task_key"] for _, params in self.psycopg.executions], ["only"])
        self.assertFalse((self.root / "runs.jsonl").exists())


if __name__ == "__main__":
    unittest.main()
