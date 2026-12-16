"""Run only reviewed unit modules, identically in CI and local development."""

import argparse
import os
import socket
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import url2pathname

ROOT = Path(__file__).resolve().parents[1]
# Opt in after reviewing fixtures and imports. HTTP, real DB/Alembic and
# shell-driven checks stay out of this entry point pending CATF migration.
UNIT_MODULES = (
    "test_block_f_ses_configuration_set.py",
    "test_block_g_aws_credential_guard.py",
    "test_block_g_routed_path_hardening.py",
    "test_cors_settings.py",
    "test_email_configuration.py",
    "test_email_provider.py",
    "test_email_templates.py",
    "test_list_search.py",
    "test_models.py",
    "test_notification_boundaries.py",
    "test_notification_localization.py",
    "test_numbering.py",
    "test_numbering_receipt_date.py",
    "test_order_comments.py",
    "test_pdf_layout_render_error.py",
    "test_rbac_phase2.py",
    "test_report_filename.py",
    "test_report_json_contract.py",
    "test_report_layout.py",
    "test_report_template_version_model.py",
    "test_report_template_version_schema.py",
    "test_sample_status_labels.py",
    "test_schemas.py",
    "test_security.py",
)


def is_coverage_database(database: str, scratch: Path) -> bool:
    if database.startswith("file:"):
        # Coverage probes journals and combines shards using read-only SQLite URIs.
        # Do not accept other query modes, authorities or noncanonical paths.
        try:
            uri_path = Path(url2pathname(urlsplit(database).path))
            if not uri_path.is_absolute():
                return False
            target = uri_path.resolve()
        except (OSError, RuntimeError, ValueError):
            return False
        if database not in (target.as_uri() + "?mode=ro", target.as_uri() + "?mode=ro&immutable=1"):
            return False
    else:
        target = Path(database).resolve()
    return target.parent == scratch and (
        target.name == ".coverage" or target.name.startswith(".coverage.")
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--collect-only", action="store_true")
    args = parser.parse_args()
    tests = ROOT / "tests"
    paths = [tests / name for name in UNIT_MODULES]
    if not paths or len(set(paths)) != len(paths) or any(
        not p.is_file() or p.resolve().parent != tests for p in paths
    ):
        parser.error("expected a nonempty, unique allowlist of top-level test files")

    # Settings resolve .env relative to cwd. Start in an empty directory,
    # and pass only synthetic configuration (do not inherit shell/cloud config).
    with tempfile.TemporaryDirectory(prefix="celuma-unit-") as scratch:
        scratch_path = Path(scratch).resolve()
        directory = str(scratch_path)
        os.chdir(directory)
        os.environ.clear()
        os.environ.update(
            HOME=directory,
            TMPDIR=directory,
            ENV="test",
            DATABASE_URL="sqlite:///:memory:",
            JWT_SECRET="celuma-unit-tests-synthetic-only-not-for-use",
            AWS_EC2_METADATA_DISABLED="true",
            PYTEST_DISABLE_PLUGIN_AUTOLOAD="1",
            COVERAGE_FILE=str(Path(directory) / ".coverage"),
        )
        sys.path.insert(0, str(ROOT))
        import pytest
        from sqlalchemy import event
        from sqlalchemy.engine import Engine

        violations: set[str] = set()

        def deny(kind: str) -> None:
            violations.add(kind)
            raise RuntimeError(f"External effect blocked by unit profile: {kind}")

        def audit(kind: str, details: tuple) -> None:
            # urllib3 probes local IPv6 support with a loopback bind on port 0.
            # It does not listen or connect during that probe.
            if kind == "socket.bind":
                sock, address = details
                if sock.family == socket.AF_INET6 and address[:2] == ("::1", 0):
                    return
                deny(kind)
            if kind in {
                "socket.connect", "socket.getaddrinfo",
                "socket.gethostbyname", "socket.gethostbyaddr", "socket.getnameinfo",
                "socket.sendto", "socket.sendmsg", "subprocess.Popen", "os.system",
                "os.posix_spawn", "os.exec", "os.fork", "os.forkpty",
            }:
                deny(kind)
            if kind == "sqlite3.connect":
                # pytest-cov writes its report database only inside this run.
                database = os.fspath(details[0])
                if database == ":memory:":
                    return
                if is_coverage_database(database, scratch_path):
                    return
                deny("persistent SQLite connection")

        # Local tripwires for accidental I/O, not a sandbox for untrusted code.
        sys.addaudithook(audit)

        @event.listens_for(Engine, "do_connect")
        def reject_external_database(dialect, _record, _args, _params):
            if dialect.name != "sqlite":
                deny("non-SQLite database connection")

        options = [
            "-p", "no:cacheprovider",
            "--rootdir", str(ROOT),
            "--confcutdir", str(tests),
            "--tb=short",
            "--strict-markers",
        ]
        if args.collect_only:
            options.append("--collect-only")
        else:
            options.extend(("-p", "pytest_cov.plugin", "--cov=app", "--cov-branch", "--cov-report=term-missing"))
        result = pytest.main([*options, *map(str, paths)])
        if violations:
            print(f"Unit profile attempted external effects: {', '.join(sorted(violations))}", file=sys.stderr)
            return 1
        return int(result)


if __name__ == "__main__":
    raise SystemExit(main())
