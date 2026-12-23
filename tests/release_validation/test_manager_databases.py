"""Exercise context-bound credential revisions across real third-party providers."""

import json
import secrets
import shutil

import pytest

from .conftest import assert_ok
from .test_database_providers import (
    DATABASE_CASES,
    init_when_database_is_ready,
    start_database_container,
)

pytestmark = [
    pytest.mark.release_validation,
    pytest.mark.release_external,
    pytest.mark.release_docker,
    pytest.mark.release_databases,
]


@pytest.mark.parametrize("case", DATABASE_CASES, ids=[c.provider for c in DATABASE_CASES])
@pytest.mark.parametrize("version", [1, 2, 3])
def test_separate_contexts_one_authority(
    case, version, tmp_path, cli, cleanup_stack, unique_name, monkeypatch
):
    cleanup_stack.add(lambda: shutil.rmtree(tmp_path, ignore_errors=True))
    port = start_database_container(
        case, name="w4-" + unique_name, host_port=0, cleanup_stack=cleanup_stack
    )
    dsn = case.dsn_template.format(port=port)
    assert_ok(
        init_when_database_is_ready(
            cli, case=case, root=tmp_path / "one", dsn=dsn, user_schema=version
        )
    )

    if version < 3:
        from sftpwarden.contexts import resolve_context
        from sftpwarden.services.identity_upgrade import upgrade_identities
        from sftpwarden.services.users import UserService
        from sftpwarden.users import SFTPUser

        monkeypatch.setenv("SFTPWARDEN_HOME", str(cli.home))
        entry = resolve_context(context_name=case.provider)
        provider = UserService(context_name=entry.name).provider
        if case.provider != "mongodb":
            # Reproduce a 1.4 table in this test's newly created empty database.
            provider._checked_mutation(
                lambda cursor: cursor.execute("alter table sftp_users drop column account_id")
            )
        prior = SFTPUser(username="legacy", disabled=True)
        provider.mutate_user(provider.read(), prior.username, prior)
        assert upgrade_identities() == {case.provider: "prepared"}
        after = provider.read().users[0]
        assert after.account_id and after.model_copy(update={"account_id": None}) == prior
        assert upgrade_identities() == {case.provider: "current"}
        assert provider.read().users == [after]

    def private(name):
        path = tmp_path / name
        path.touch(mode=0o600)
        path.write_text(secrets.token_urlsafe(24))
        return path

    master = private("first-master")
    assert_ok(
        cli.run(
            "context",
            "password-manager",
            "enable",
            "--master-file",
            master,
            "--recovery-out",
            tmp_path / "first-code",
        )
    )
    assert_ok(
        cli.run(
            "user",
            "create",
            "alice",
            "--password-file",
            private("issued"),
            "--master-file",
            master,
            "--no-refresh",
        )
    )

    def status(context):
        result = cli.run("user", "password", "status", "alice", "--context", context, "--json")
        assert_ok(result)
        return json.loads(result.stdout)["availability"]

    assert status(case.provider) == "current"
    other = private("second-master")
    assert_ok(
        cli.run(
            "init",
            "second",
            "--root",
            tmp_path / "two",
            "--provider",
            case.provider,
            "--dsn",
            dsn,
            "--master-file",
            other,
            "--recovery-out",
            tmp_path / "second-code",
            "--user-schema",
            str(version),
            "--yes",
        )
    )
    assert status("second") == "verifier_only"
    assert_ok(
        cli.run(
            "user",
            "update",
            "alice",
            "--password-file",
            private("replacement"),
            "--master-file",
            other,
            "--no-refresh",
        )
    )
    assert status("second") == "current"
    assert status(case.provider) == "stale"
