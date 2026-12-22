"""Parallel release gates must preserve complete, non-overlapping acceptance coverage."""

import runpy
from pathlib import Path
from types import SimpleNamespace

import pytest

module = runpy.run_path("tools/run_release_gates.py")
group_for = module["group_for"]
Selection = module["Selection"]


def test_login_failure_is_not_masked_by_the_other_clients_or_leaked(monkeypatch):
    from tests.release_validation import shared_client, test_bounded_load, test_shared_runtime

    closed = []
    client = SimpleNamespace(close=lambda: closed.append(True))
    monkeypatch.setattr(shared_client, "Channel", lambda *_: client)

    def rejected(*args):
        raise ConnectionResetError("sensitive server message")

    monkeypatch.setattr(test_shared_runtime, "start_probe", lambda *_: rejected)
    accounts = ["first", "second"]
    server = SimpleNamespace(port=22, users={name: {} for name in accounts})
    identities = dict.fromkeys(accounts, (None, None))
    with pytest.raises(
        pytest.fail.Exception, match="FTPS client 1 login: ConnectionResetError"
    ) as error:
        test_bounded_load.mixed_transfers(server, accounts, True, 2, identities)
    assert "sensitive server message" not in str(error.value)
    assert closed == [True]


def test_independent_contracts_are_selected_once_and_platform_gates_stay_external():
    assert group_for(Path("test_cli_surface.py"), {"release_validation"}) == "contracts"
    assert group_for(Path("test_bounded_load.py"), {"release_external"}) == "load"
    for marker in ("release_kubernetes", "release_helm"):
        assert group_for(Path("future_cluster.py"), {marker, "release_external"}) == "cluster"
    for group, files in module["EXTERNAL_GROUPS"].items():
        for path in files:
            markers = {"release_external"}
            if path == "legacy_143_migration.py":
                markers.add("release_legacy_reader")
            assert group_for(Path(path), markers) == group


def test_historical_reader_runs_on_both_architectures():
    path = Path("legacy_143_migration.py")
    for missing in (set(), {"release_external"}, {"release_legacy_reader"}):
        with pytest.raises(ValueError, match="both architectures"):
            group_for(path, missing)
    with pytest.raises(ValueError, match="both architectures"):
        group_for(path, {"release_external", "release_legacy_reader", "release_upgrade"})


def test_unassigned_external_test_blocks_the_release_instead_of_disappearing():
    with pytest.raises(ValueError, match="exactly one"):
        group_for(Path("test_new_external_feature.py"), {"release_external"})


def test_required_matrix_covers_the_release_and_each_audit_regression():
    import ast
    import json

    data = json.loads(Path("tests/release_validation/acceptance.json").read_text())
    assert set(data["requirements"]) == {f"R{i}" for i in range(1, 10)}
    for key, prefix, count in (("fast", "F", 10), ("checks", "C", 5)):
        assert set(data[key]) == {f"{prefix}{i:02}" for i in range(1, count + 1)}
        assert all(Path(path).is_file() for path in data[key].values())
    assert set(data["ordinary"]) == {f"A{i:02}" for i in range(1, 9)}
    cases = {f"V{i:02}" for i in range(1, 43)}
    assert {v for row in data["requirements"].values() for v in row.split()} == cases
    assert {v for _, row, _, _ in data["assignments"] for v in row.split()} == cases
    assert {row[0] for row in data["assignments"]} == set(module["GROUPS"])
    defined = {
        n.name
        for p in (
            Path("tests/cli/test_password_manager.py"),
            Path("tests/services/test_password_guards.py"),
        )
        for n in ast.walk(ast.parse(p.read_text()))
        if isinstance(n, ast.FunctionDef)
    }
    assert {name for row in data["ordinary"].values() for name in row.split()} <= defined


def test_native_results_must_match_each_other_and_the_reviewed_inventory(tmp_path, monkeypatch):
    import hashlib
    import json

    evidence = runpy.run_path("tools/release_evidence.py")
    for field in ("GITHUB_RUN_ID", "GITHUB_SHA", "GITHUB_RUN_ATTEMPT"):
        monkeypatch.setenv(field, "candidate")
    jobs = evidence["matrix"]()
    assert len(jobs) == 18
    for arch in ("amd64", "arm64"):
        a, b = (jobs[f"cluster-{arch}-{profile}"] for profile in ("a", "b"))
        assert len(a) == len(b) == 11
        assert set(a).isdisjoint(b)
        assert all(sum("[143-" in node for node in group) == 1 for group in (a, b))
    assert len(jobs["cluster-amd64-upgrade"]) == 5
    for job, nodes in jobs.items():
        if "arm64" in job:
            assert not any("[130-" in node for node in nodes)
        report = tmp_path / job / "results.xml"
        report.parent.mkdir()
        report.write_text(f'<testsuite name="{job}" />')
        data = dict(
            job=job,
            nodes=nodes,
            identity=evidence["identity"](),
            images=dict(runtime="sha256:" + "f" * 64, watcher="sha256:" + "a" * 64),
            wheel="b" * 64,
            junit=hashlib.sha256(report.read_bytes()).hexdigest(),
        )
        (report.parent / f"receipt-{job}.json").write_text(json.dumps(data))
    verify = evidence["verify"]
    verify(tmp_path)
    path = tmp_path / "load-arm64-current" / "receipt-load-arm64-current.json"
    original = json.loads(path.read_text())
    for field, invalid in (
        ("nodes", original["nodes"][:-1]),
        ("nodes", original["nodes"] * 2),
        ("identity", {}),
        ("wheel", "d" * 64),
        ("junit", "c" * 64),
        ("images", dict(original["images"], runtime="sha256:" + "e" * 64)),
    ):
        path.write_text(json.dumps({**original, field: invalid}))
        with pytest.raises(ValueError):
            verify(tmp_path)
    path.write_text(json.dumps(original))
    (path.parent / "results.xml").unlink()
    with pytest.raises(ValueError, match="JUnit"):
        verify(tmp_path)
    path.unlink()
    with pytest.raises(ValueError, match="Missing jobs"):
        verify(tmp_path)


def test_cluster_workflow_partitions_the_full_reviewed_inventory(monkeypatch):
    import json

    jobs = module["EVIDENCE"]["matrix"]()
    cluster = json.loads(Path("tests/release_validation/inventory.json").read_text())["cluster"]
    items = [
        SimpleNamespace(
            name=name,
            path=Path(file),
            nodeid=f"tests/release_validation/{file}::{name}",
            iter_markers=lambda: [SimpleNamespace(name="release_kubernetes")],
            user_properties=[],
        )
        for file, names in cluster.items()
        for name in names
    ]
    config = SimpleNamespace(
        pluginmanager=SimpleNamespace(getplugin=lambda _: None),
        hook=SimpleNamespace(pytest_deselected=lambda items: None),
    )
    monkeypatch.setenv("GITHUB_SHA", "candidate")
    observed = []
    for profile in ("a", "b", "upgrade"):
        monkeypatch.setenv("SFTPWARDEN_GATE_PROFILE", profile)
        selected = items.copy()
        selection = Selection("cluster")
        selection.pytest_collection_modifyitems(config, selected)
        selection.pytest_collection_finish(SimpleNamespace(items=selected))
        assert sorted(selection.observed) == sorted(jobs[f"cluster-amd64-{profile}"])
        observed.extend(selection.observed)
    assert sorted(observed) == sorted(item.nodeid for item in items)
    monkeypatch.setenv("SFTPWARDEN_GATE_PROFILE", "unknown")
    with pytest.raises(pytest.UsageError, match="Unknown cluster profile"):
        Selection("cluster").pytest_collection_modifyitems(config, items)


def test_missing_transport_or_duplicate_parameter_blocks_approval():
    expected = set(module["obligations"]("delivery", legacy=False))
    name = "test_legacy_delivery_over_ssh[ftps-remote-only]"
    assert name in expected
    check = module["check_inventory"]
    check(expected, list(expected))
    for bad in (list(expected - {name}), [*expected, name]):
        with pytest.raises(pytest.UsageError, match="required observations"):
            check(expected, bad)


@pytest.mark.parametrize("failure", ["skip", "teardown", "missing", None])
def test_require_observed_execution_and_cleanup(monkeypatch, failure):
    monkeypatch.setenv("SFTPWARDEN_GATE_PROFILE", "current")
    monkeypatch.setenv("GITHUB_SHA", "synthetic")
    selection = Selection("load")
    items = [
        SimpleNamespace(name=name, nodeid=name, user_properties=[])
        for name in module["obligations"]("load", legacy=False)
    ]
    session = SimpleNamespace(
        items=items,
        exitstatus=0,
        config=SimpleNamespace(
            option=SimpleNamespace(collectonly=False),
            pluginmanager=SimpleNamespace(getplugin=lambda _: None),
        ),
    )
    selection.pytest_collection_finish(session)
    for item in items:
        for stage in ("setup", "call", "teardown"):
            if failure == "missing" and stage == "call":
                continue
            selection.pytest_runtest_logreport(
                SimpleNamespace(
                    nodeid=item.name, when=stage, passed=stage != failure and failure != "skip"
                )
            )
    selection.pytest_sessionfinish(session, 0)
    assert bool(session.exitstatus) == bool(failure)


def test_collection_partition_preserves_each_case_and_rejects_empty_selection():
    def item(path, markers):
        return SimpleNamespace(
            nodeid=path,
            path=Path(path),
            iter_markers=lambda: [SimpleNamespace(name=name) for name in markers],
        )

    contract = item("test_cli_surface.py", {"release_validation"})
    external = item("test_auth_policy.py", {"release_external"})
    dropped = []
    config = SimpleNamespace(
        pluginmanager=SimpleNamespace(getplugin=lambda _: None),
        hook=SimpleNamespace(pytest_deselected=lambda items: dropped.extend(items)),
    )
    items = [contract, external]
    Selection("policy").pytest_collection_modifyitems(config, items)
    assert items == [external]
    assert dropped == [contract]
    with pytest.raises(pytest.UsageError, match="Duplicate release case"):
        Selection("policy").pytest_collection_modifyitems(config, [external, external])
    with pytest.raises(pytest.UsageError, match="No release cases"):
        Selection("load").pytest_collection_modifyitems(config, items)
    with pytest.raises(pytest.UsageError, match="Assign external"):
        Selection("policy").pytest_collection_modifyitems(
            config, [item("unknown.py", {"release_external"})]
        )


def test_recovery_requires_all_portable_migrations_when_reader_is_installed(monkeypatch):
    monkeypatch.setenv("SFTPWARDEN_LEGACY_PYTHON", "/isolated/bin/python")
    item = SimpleNamespace(
        nodeid="legacy_143_migration.py::test_installed_migration[1-yaml]",
        path=Path("legacy_143_migration.py"),
        name="test_installed_migration[1-yaml]",
        iter_markers=lambda: [
            SimpleNamespace(name=name) for name in ("release_external", "release_legacy_reader")
        ],
    )
    with pytest.raises(pytest.UsageError, match="Missing portable migrations: .*2-sqlite"):
        Selection("recovery").pytest_collection_modifyitems(None, [item])
    with pytest.raises(pytest.UsageError, match="Duplicate release case"):
        Selection("recovery").pytest_collection_modifyitems(None, [item, item])
