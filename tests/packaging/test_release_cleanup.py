"""A disposable alias must never grant ownership of the supplied candidate image."""

import json
from contextlib import ExitStack
from types import SimpleNamespace

import pytest

from tests.release_validation import conftest as release


@pytest.mark.parametrize("present", [False, True])
def test_pinned_database_image_is_shared_but_containers_are_not(monkeypatch, tmp_path, present):
    image = "db:1@sha256:" + "a" * 64
    actions = []
    borrowed = present

    def run(args, **_):
        nonlocal present
        if args[1:3] == ["image", "inspect"]:
            return SimpleNamespace(returncode=int(not present), stderr="No such image")
        actions.append(args[1:])
        if args[1] == "pull":
            present = True
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(release, "run_external", run)
    with ExitStack() as images:
        for name in ("first", "second"):
            stack = release.CleanupStack(tmp_path, images)
            stack.ensure_database_image(image)
            stack.add(lambda name=name: release.remove_docker_container(name))
            stack.close()
            assert actions[-1] == ["rm", "-f", "-v", name]
    assert actions.count(["pull", image]) == int(not borrowed)
    assert actions.count(["image", "rm", image]) == int(not borrowed)
    if not borrowed:
        assert actions[-1] == ["image", "rm", image]


def test_unverified_database_image_ownership_never_grants_cleanup(monkeypatch, tmp_path):
    def run(args, **_):
        assert args[1:3] == ["image", "inspect"]
        return SimpleNamespace(returncode=1, stderr="daemon unavailable")

    monkeypatch.setattr(release, "run_external", run)
    stack = release.CleanupStack(tmp_path)
    with pytest.raises(ValueError, match="pinned"):
        stack.ensure_database_image("db:latest")
    with pytest.raises(pytest.fail.Exception, match="ownership"):
        stack.ensure_database_image("db@sha256:" + "a" * 64)
    stack.close()


def test_owned_container_cleanup_removes_its_anonymous_volumes(monkeypatch):
    commands = []

    def run(args, **_):
        commands.append(args)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(release, "run_external", run)
    release.remove_docker_container("owned-database")
    assert commands == [["docker", "rm", "-f", "-v", "owned-database"]]


def test_restoring_a_local_alias_preserves_the_borrowed_candidate(monkeypatch):
    commands = []
    monkeypatch.setattr(release, "docker_image_id", lambda _: "candidate-id")
    monkeypatch.setattr(release, "run_external", lambda args, **_: commands.append(args))
    release.preserve_or_remove_image("sftpwarden:local", "original-id")
    assert commands == [["docker", "image", "tag", "original-id", "sftpwarden:local"]]


@pytest.mark.parametrize(
    "references", [{}, {"RepoTags": ["borrowed:tag"]}, {"RepoDigests": ["repo@sha256:digest"]}]
)
def test_owned_build_is_removed_only_after_its_last_reference_is_gone(monkeypatch, references):
    commands = []
    monkeypatch.setattr(release, "docker_image_id", lambda _: "created-id")

    def run(args, **_):
        commands.append(args)
        return SimpleNamespace(stdout=json.dumps([references]))

    monkeypatch.setattr(release, "run_external", run)
    release.preserve_or_remove_image("sftpwarden:local", "original-id", created_image=True)
    assert (["docker", "image", "rm", "created-id"] in commands) == (not references)


def test_restoration_failure_stops_cleanup_instead_of_losing_the_original(monkeypatch):
    monkeypatch.setattr(release, "docker_image_id", lambda _: "candidate-id")

    def run(args, **kwargs):
        assert args[2] == "tag" and kwargs.get("check", True)
        raise OSError("restoration failed")

    monkeypatch.setattr(release, "run_external", run)
    with pytest.raises(OSError, match="restoration failed"):
        release.preserve_or_remove_image("sftpwarden:local", "original-id", created_image=True)
