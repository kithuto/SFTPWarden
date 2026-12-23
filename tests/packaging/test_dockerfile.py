from __future__ import annotations

from pathlib import Path


def test_source_and_wheel_images_upgrade_alpine_in_the_shared_base() -> None:
    for image in ("runtime", "watcher"):
        dockerfile = Path(f"docker/{image}/Dockerfile").read_text(encoding="utf-8")
        base, variants = dockerfile.split("FROM base AS dependencies", 1)
        commands = " ".join(base.replace("\\\n", " ").split())
        assert "RUN apk upgrade --no-cache && apk add --no-cache" in commands
        assert "'zlib>=1.4-r0'" in base
        assert "FROM base AS installed-dependencies" in variants
        if image == "watcher":
            assert "vsftpd" not in dockerfile and "pam_sftpwarden" not in dockerfile
        for variant in ("source", "wheel"):
            assert f"FROM installed-dependencies AS {image}-{variant}" in variants


def test_dockerfile_keeps_runtime_lightweight() -> None:
    dockerfile = Path("docker/runtime/Dockerfile").read_text(encoding="utf-8")
    entrypoint = Path("docker/runtime/entrypoint.sh").read_text(encoding="utf-8")

    assert "EXPOSE 22" in dockerfile
    assert "apk add --no-cache" in dockerfile
    builder, runtime = dockerfile.split("FROM ${PYTHON_BASE} AS base", 1)
    assert "build-base" in builder and "build-base" not in runtime
    assert "COPY --from=session-build /out/ /" in runtime
    assert "gcc" in builder and "gcc" not in runtime
    assert "pam_sftpwarden.so" in builder and "ARG VSFTPD_VERSION=3.0.5-r3" in builder
    assert '"vsftpd=$VSFTPD_VERSION"' in runtime
    assert "COPY --from=ftp-build /out/ /" in runtime
    assert "sha256sum -c usr/share/sftpwarden/vsftpd.sha256" in runtime
    assert "apt-get" not in dockerfile
    assert "tini" in dockerfile
    assert "--no-cache-dir" in dockerfile
    assert "--no-compile" in dockerfile
    assert "/usr/local/bin/pip*" in dockerfile
    assert "site-packages/pip*" in dockerfile
    assert "__pycache__" in dockerfile
    assert "*.pyc" in dockerfile
    assert "COPY sftpwarden ./sftpwarden" in dockerfile
    assert "docker/runtime/entrypoint.sh" in dockerfile
    assert "docker/runtime/sshd_config.template" in dockerfile
    assert "SFTPWARDEN_NOFILE_LIMIT" in entrypoint
    assert "ulimit -n" in entrypoint
    assert not Path("Dockerfile").exists()
    assert not Path("docker/entrypoint.sh").exists()
    assert not Path("docker/sshd_config").exists()


def test_watcher_dockerfile_uses_flat_package_layout() -> None:
    dockerfile = Path("docker/watcher/Dockerfile").read_text(encoding="utf-8")

    assert "COPY sftpwarden ./sftpwarden" in dockerfile
    assert "--no-cache-dir --no-compile" in dockerfile
    assert "/usr/local/bin/pip*" in dockerfile
    assert "site-packages/pip*" in dockerfile
    assert "__pycache__" in dockerfile


def test_release_workflows_exist() -> None:
    workflows = {path.name for path in Path(".github/workflows").glob("*.yml")}

    assert workflows >= {
        "ci.yml",
        "docker.yml",
        "docs.yml",
        "release.yml",
        "security.yml",
    }


def test_public_repository_templates_exist() -> None:
    expected = [
        "LICENSE",
        "SECURITY.md",
        "CONTRIBUTING.md",
        "CODE_OF_CONDUCT.md",
        ".github/PULL_REQUEST_TEMPLATE.md",
        ".github/ISSUE_TEMPLATE/bug_report.md",
        ".github/ISSUE_TEMPLATE/feature_request.md",
    ]

    for path in expected:
        assert Path(path).exists(), f"missing public repository file: {path}"
