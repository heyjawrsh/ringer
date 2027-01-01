"""Eval database server verification and local fallback, without a database."""

import importlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ringer import EvalConfig, EvalLogger, PostgresEvalConfig


STAND_IN = '''
calls = []
executions = []
failure = None


class Connection:
    def execute(self, sql, params):
        executions.append((sql, params))

    def close(self):
        pass


def connect(*args, **kwargs):
    calls.append((args, kwargs))
    if failure is not None:
        raise failure
    return Connection()
'''


class EvalTLSTests(unittest.TestCase):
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
        self.row = {"run_id": "tls-test", "verdict": "PASS", "notes": "test row"}
        self.case_count = 0

    def run_case(self, kind="file", overrides=None, failure=None):
        self.case_count += 1
        case = self.root / str(self.case_count)
        case.mkdir()
        cert = case / "root-ca.crt"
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
        creds = {
            "SUPABASE_DB_HOST": "db.example.test",
            "SUPABASE_DB_PORT": "6543",
            "SUPABASE_DB_USER": "test-user",
            "SUPABASE_DB_PASSWORD": "test-password",
            "SUPABASE_DB_NAME": "test-db",
            "SUPABASE_DB_SSLROOTCERT": str(cert),
        }
        creds.update(overrides or {})
        env_file = case / "supabase.env"
        env_file.write_text(
            "".join(f"{key}={value}\n" for key, value in creds.items() if value is not None),
            encoding="utf-8",
        )
        self.psycopg.calls.clear()
        self.psycopg.executions.clear()
        self.psycopg.failure = failure
        output = case / "out" / "eval.jsonl"
        logger = EvalLogger(EvalConfig(
            backend="postgres", jsonl_path=output,
            postgres=PostgresEvalConfig(env_file=env_file),
        ))
        calls_at_init = list(self.psycopg.calls)
        try:
            logger.log_attempt(self.row)
        finally:
            logger.close()
        self.assertEqual(self.psycopg.calls, calls_at_init, "logging must not reconnect")
        rows = [json.loads(line) for line in output.read_text().splitlines()] if output.exists() else []
        return str(cert), rows

    def assert_verified_call(self, cert):
        self.assertEqual(self.psycopg.calls, [((), {
            "host": "db.example.test",
            "port": 6543,
            "user": "test-user",
            "password": "test-password",
            "dbname": "test-db",
            "autocommit": True,
            "connect_timeout": 5,
            "sslmode": "verify-full",
            "sslrootcert": cert,
            "require_auth": "scram-sha-256",
            "gssencmode": "disable",
        })])

    def assert_fallback(self, rows, reason):
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["log_sink"], "jsonl")
        self.assertEqual(rows[0]["fallback_reason"], reason)
        self.assertEqual({key: rows[0][key] for key in self.row}, self.row)
        self.assertEqual(self.psycopg.executions, [])

    def test_regular_certificate_and_symlink_verify_server(self):
        for kind in ("file", "symlink"):
            with self.subTest(kind=kind):
                cert, rows = self.run_case(kind)
                self.assert_verified_call(cert)
                self.assertEqual(rows, [])
                self.assertEqual(len(self.psycopg.executions), 1)
                self.assertEqual(self.psycopg.executions[0][1], self.row)

    def test_env_file_cannot_weaken_connection_options(self):
        keys = (
            "SUPABASE_DB_SSLMODE", "PGSSLMODE", "SSLMODE", "sslmode",
            "DB_SSLMODE", "SUPABASE_SSLMODE", "SUPABASE_DB_REQUIRE_AUTH",
            "SUPABASE_DB_GSSENCMODE",
        )
        for value in ("disable", "require", "allow", "prefer"):
            with self.subTest(value=value):
                cert, rows = self.run_case(overrides=dict.fromkeys(keys, value))
                self.assert_verified_call(cert)
                self.assertEqual(rows, [])

    def test_missing_and_empty_certificate_key(self):
        for value in (None, ""):
            with self.subTest(value=value):
                _, rows = self.run_case(overrides={"SUPABASE_DB_SSLROOTCERT": value})
                self.assertEqual(self.psycopg.calls, [])
                self.assert_fallback(rows, "missing Supabase env keys: SUPABASE_DB_SSLROOTCERT")

    def test_missing_keys_precede_certificate_validation(self):
        for cert_value in (None, "", "/nonexistent/root-ca.crt"):
            with self.subTest(cert_value=cert_value):
                _, rows = self.run_case(overrides={
                    "SUPABASE_DB_HOST": None,
                    "SUPABASE_DB_SSLROOTCERT": cert_value,
                })
                self.assertEqual(self.psycopg.calls, [])
                reason = "missing Supabase env keys: SUPABASE_DB_HOST"
                if not cert_value:
                    reason += ", SUPABASE_DB_SSLROOTCERT"
                self.assert_fallback(rows, reason)

    def test_invalid_certificate_paths_never_connect(self):
        for kind in ("missing", "directory", "dangling", "fifo"):
            with self.subTest(kind=kind):
                cert, rows = self.run_case(kind)
                self.assertEqual(self.psycopg.calls, [])
                self.assert_fallback(rows, f"Supabase root certificate not found: {cert}")

    def test_connection_failures_fall_back_without_retry(self):
        failures = [
            RuntimeError("certificate verify failed"),
            ValueError('invalid connection option "require_auth"'),
            TypeError("connect() got an unexpected keyword argument 'require_auth'"),
        ]
        for failure in failures:
            with self.subTest(failure=str(failure)):
                cert, rows = self.run_case(failure=failure)
                self.assert_verified_call(cert)
                self.assert_fallback(rows, f"Supabase connect failed: {failure}")


if __name__ == "__main__":
    unittest.main()
