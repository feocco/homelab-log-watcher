from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path

ALPINE_URL = (
    "https://dl-cdn.alpinelinux.org/alpine/v3.24/releases/x86_64/"
    "alpine-minirootfs-3.24.0-x86_64.tar.gz"
)
CACHE_ROOT = Path("/tmp/homelab-log-watcher-alpine-3.24.0")
SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "provision-watcher-user.sh"
UNSHARE = ["unshare", "--mount", "--map-root-user"]


def _id(value: str) -> str:
    if not value.isdigit():
        raise ValueError(f"expected a numeric id, got {value!r}")
    return value


def _rows(path: Path) -> list[list[str]]:
    rows: list[list[str]] = []
    for line in path.read_text().splitlines():
        if line and not line.startswith("#"):
            rows.append(line.split(":"))
    return rows


def _only_row(rows: list[list[str]], column: int, value: str) -> list[str]:
    matches = [row for row in rows if len(row) > column and row[column] == value]
    assert len(matches) == 1, matches
    return matches[0]


def _has_gid(user: list[str], groups: list[list[str]], gid: str) -> bool:
    if user[3] == gid:
        return True
    for row in groups:
        if len(row) > 3 and row[2] == gid and user[0] in row[3].split(","):
            return True
    return False


def _enable_userns() -> None:
    probe = subprocess.run([*UNSHARE, "true"], capture_output=True, text=True, check=False)
    if probe.returncode == 0:
        return
    subprocess.run(
        ["sudo", "sysctl", "-w", "kernel.apparmor_restrict_unprivileged_userns=0"],
        capture_output=True,
        text=True,
        check=False,
    )
    probe = subprocess.run([*UNSHARE, "true"], capture_output=True, text=True, check=False)
    if probe.returncode != 0:
        detail = probe.stderr or probe.stdout or "unshare failed"
        raise AssertionError(f"user namespace is not available for the Alpine check\n{detail}")


@lru_cache(maxsize=1)
def alpine_root() -> Path:
    _enable_userns()
    override = os.environ.get("ALPINE_ROOT")
    if override:
        root = Path(override)
    else:
        root = CACHE_ROOT
        if not (root / "bin" / "busybox").is_file():
            root.mkdir(parents=True, exist_ok=True)
            archive = root.parent / "alpine-minirootfs-3.24.0-x86_64.tar.gz"
            if not archive.is_file():
                urllib.request.urlretrieve(ALPINE_URL, archive)
            subprocess.run(["tar", "-C", str(root), "-xzf", str(archive)], check=True)
    if not (root / "bin" / "busybox").is_file():
        raise AssertionError(f"Alpine root has no busybox: {root}")
    return root


@contextmanager
def _provision(
    source: Path,
    *,
    uid: str = "1000",
    gid: str = "1000",
    docker_gid: str = "999",
    setup: str = "true",
) -> Iterator[tuple[subprocess.CompletedProcess[str], Path]]:
    uid = _id(uid)
    gid = _id(gid)
    docker_gid = _id(docker_gid)
    dest = Path(tempfile.mkdtemp(prefix="watcher-provision-"))
    try:
        subprocess.run(["cp", "-a", f"{source}/.", str(dest)], check=True)
        shutil.copy(SCRIPT, dest / "provision-watcher-user.sh")
        (dest / "provision-watcher-user.sh").chmod(0o755)
        inner = "\n".join(
            [
                "set -eu",
                f"export WATCHER_UID={uid}",
                f"export WATCHER_GID={gid}",
                f"export DOCKER_GID={docker_gid}",
                setup,
                "/provision-watcher-user.sh",
            ]
        )
        result = subprocess.run(
            [*UNSHARE, "chroot", str(dest), "/bin/sh", "-c", inner],
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        yield result, dest
    finally:
        shutil.rmtree(dest)


def _assert_member(
    source: Path,
    *,
    uid: str,
    gid: str,
    docker_gid: str,
    setup: str = "true",
    user_name: str | None = None,
    primary_group_name: str | None = None,
    socket_group_name: str | None = None,
    absent_group_names: tuple[str, ...] = (),
) -> None:
    with _provision(
        source,
        uid=uid,
        gid=gid,
        docker_gid=docker_gid,
        setup=setup,
    ) as (result, dest):
        detail = f"{result.stdout}\n{result.stderr}"
        assert result.returncode == 0, detail
        passwd = _rows(dest / "etc" / "passwd")
        groups = _rows(dest / "etc" / "group")
        user = _only_row(passwd, 2, uid)
        if user_name is not None:
            assert user[0] == user_name
        assert _has_gid(user, groups, docker_gid), detail
        if primary_group_name is not None:
            assert _only_row(groups, 2, gid)[0] == primary_group_name
        if socket_group_name is not None:
            assert _only_row(groups, 2, docker_gid)[0] == socket_group_name
        for name in absent_group_names:
            assert all(row[0] != name for row in groups)


def test_reuses_existing_docker_gid() -> None:
    root = alpine_root()
    original = _only_row(_rows(root / "etc" / "group"), 2, "999")[0]
    assert original
    _assert_member(
        root,
        uid="1000",
        gid="1000",
        docker_gid="999",
        user_name="watcher",
        primary_group_name="watcher",
        socket_group_name=original,
        absent_group_names=("docker",),
    )


def test_reuses_existing_watcher_uid() -> None:
    _assert_member(
        alpine_root(),
        uid="1000",
        gid="1000",
        docker_gid="2501",
        setup="adduser -S -D -H -u 1000 -G users taken",
        user_name="taken",
        primary_group_name="watcher",
    )


def test_reuses_existing_watcher_gid() -> None:
    root = alpine_root()
    _assert_member(
        root,
        uid="1000",
        gid="1000",
        docker_gid="999",
        setup="addgroup -g 1000 -S takengrp",
        user_name="watcher",
        primary_group_name="takengrp",
        socket_group_name=_only_row(_rows(root / "etc" / "group"), 2, "999")[0],
    )


def test_reuses_uid_and_gid_together() -> None:
    _assert_member(
        alpine_root(),
        uid="1000",
        gid="1000",
        docker_gid="999",
        setup="addgroup -g 1000 -S takengrp && adduser -S -D -H -u 1000 -G takengrp taken",
        user_name="taken",
        primary_group_name="takengrp",
    )


def test_uses_one_group_when_watcher_and_socket_gid_match() -> None:
    root = alpine_root()
    original = _only_row(_rows(root / "etc" / "group"), 2, "999")[0]
    _assert_member(
        root,
        uid="1000",
        gid="999",
        docker_gid="999",
        user_name="watcher",
        primary_group_name=original,
        socket_group_name=original,
    )


def test_creates_socket_group_when_gid_is_free() -> None:
    _assert_member(
        alpine_root(),
        uid="1000",
        gid="1000",
        docker_gid="2501",
        user_name="watcher",
        primary_group_name="watcher",
    )


def test_provision_can_run_twice() -> None:
    with _provision(alpine_root(), setup="/provision-watcher-user.sh") as (result, dest):
        detail = f"{result.stdout}\n{result.stderr}"
        assert result.returncode == 0, detail
        user = _only_row(_rows(dest / "etc" / "passwd"), 2, "1000")
        assert _has_gid(user, _rows(dest / "etc" / "group"), "999")
