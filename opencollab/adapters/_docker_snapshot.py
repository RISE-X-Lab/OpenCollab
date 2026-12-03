from __future__ import annotations

import asyncio
import os
import posixpath
import shlex
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import uuid
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager, nullcontext
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path, PurePosixPath
from typing import Any, BinaryIO

from opencollab._git_config import (
    _GIT_LOCATION_ENV,
    _evaluation_git_environment,
    _evaluation_git_refresh,
    project_git_configurations,
)
from opencollab.adapters._candidate_physical import _initialized_submodule_paths
from opencollab.adapters._env_docker import DOCKER_CONTROL_TIMEOUT_SECONDS, DockerEnvironment
from opencollab.adapters._env_local import LocalEnvironment
from opencollab.adapters._env_vm import VMEnvironment, VMTransportError
from opencollab.adapters._env_worktree import WorktreeEnvironment
from opencollab.adapters._evaluation_workspace_paths import _candidate_archive_path, _preserve_archive_spellings
from opencollab.adapters._git_patch_bytes import _complete, _patch_temporary
from opencollab.adapters._team_candidate_environment import _TeamCandidateEnvironment
from opencollab.adapters.safe_anchored_files import open_regular_read_at
from opencollab.application.async_timeout import await_owned_operation
from opencollab.application.exception_notes import add_exception_note


async def _copy_to_host(environment: Any, source: str, target: Path, *, directory: bool = False) -> None:
    delegate = environment._delegate if isinstance(environment, _TeamCandidateEnvironment) else environment
    if getattr(delegate, "local_filesystem", False):
        if directory:
            operation = asyncio.to_thread(shutil.copytree, source, target, symlinks=True, dirs_exist_ok=True)
        else:
            operation = asyncio.to_thread(shutil.copyfile, source, target)
        await await_owned_operation(operation, propagate_cancellation=True)
        return
    if isinstance(delegate, VMEnvironment):
        await delegate.copy_to_host(source, target, directory=directory)
        return
    if not isinstance(delegate, DockerEnvironment):
        raise TypeError("Workspace snapshots require a local, Docker, or VM source environment")
    await delegate.setup()
    source_path = source.rstrip("/") + "/." if directory else source
    result = await delegate._docker("cp", "--", f"{delegate._container_id}:{source_path}", str(target))
    if result.returncode or result.stdout_dropped_bytes or result.stderr_dropped_bytes:
        raise OSError("Docker source workspace copy failed")


async def _copy_artifact_to_host(environment: Any, source: str, target: Path) -> None:
    delegate = environment._delegate if isinstance(environment, _TeamCandidateEnvironment) else environment
    if isinstance(delegate, WorktreeEnvironment):
        delegate._ensure_active()
        if delegate._local_env is None:
            await delegate.setup()
        delegate = delegate._local_env
    if isinstance(delegate, LocalEnvironment):
        def copy() -> None:
            with open_regular_read_at(
                delegate._root_fd(), delegate.workspace, delegate._relative_path(source),
            ) as handle, target.open("wb") as output:
                shutil.copyfileobj(handle, output)

        await delegate._run_file_operation(copy)
        return
    relative = (
        posixpath.relpath(source, environment.workspace) if posixpath.isabs(source) else posixpath.normpath(source)
    )
    if relative == ".." or relative.startswith("../"):
        raise PermissionError("artifact path escapes workspace")
    source = posixpath.join(environment.workspace, source)
    if isinstance(delegate, DockerEnvironment):
        source = await delegate._contained_file_path(source)
    if isinstance(delegate, (DockerEnvironment, VMEnvironment)):
        try:
            await _copy_to_host(delegate, source, target)
        except (OSError, VMTransportError) as exc:
            if await _remote_path_absent(delegate, source):
                target.unlink(missing_ok=True)
                raise FileNotFoundError(source) from exc
            raise
        if not stat.S_ISREG(target.lstat().st_mode):
            raise OSError("artifact transfer requires a regular file")
        return
    target.write_text(await environment.read_file(source), encoding="utf-8")


async def _remote_path_absent(environment: Any, source: str) -> bool:
    """A successful absence probe keeps transport failures visible."""
    try:
        result = await environment.exec_cmd(f"test ! -e {shlex.quote(source)}", timeout=30)
    except Exception:
        return False
    return (
        result.returncode == 0 and not result.timed_out
        and not result.stdout_truncated and not result.stderr_truncated
        and not result.stdout_dropped_bytes and not result.stderr_dropped_bytes
    )


def _remove_marker(path: Path) -> None:
    marker = path / ".git"
    if marker.is_dir() and not marker.is_symlink():
        shutil.rmtree(marker)
    elif os.path.lexists(marker):
        marker.unlink()


@asynccontextmanager
async def _snapshot_contents(source: Any):
    probe = await source.exec_cmd(f"git -C {shlex.quote(source.workspace)} rev-parse --show-toplevel")
    _complete(probe, "Docker source repository probe", allowed=(0, 128))
    repository = probe.returncode == 0
    root = probe.stdout.removesuffix("\n") if repository else source.workspace
    prefix = posixpath.relpath(source.workspace, root) if repository else "."
    modules = await _initialized_submodule_paths(source, root, strict=True) if repository else ()
    directory = Path(tempfile.mkdtemp(prefix="opencollab-docker-import-"))
    try:
        contents = directory / "workspace"
        contents.mkdir()
        await _copy_to_host(source, root, contents, directory=True)
        if repository:
            for relative in (".", *modules):
                source_root = posixpath.normpath(posixpath.join(root, relative))
                local_root = contents.joinpath(*relative.split("/"))
                if not local_root.is_dir() or local_root.is_symlink():
                    raise RuntimeError("Docker source repository must be a physical directory")
                await await_owned_operation(asyncio.to_thread(_remove_marker, local_root), propagate_cancellation=True)
                object_format = _complete(await source.exec_cmd(
                    f"git -C {shlex.quote(source_root)} rev-parse --show-object-format",
                ), "Docker source object format").strip()
                bundle = directory / "repository.bundle"
                async with _patch_temporary(source, root, "", prefix=".docker-import-", suffix=".bundle") as remote:
                    _complete(await source.exec_cmd(
                        f"git -C {shlex.quote(source_root)} bundle create - --tags HEAD > {shlex.quote(remote)}",
                        timeout=900,
                    ), "Docker source Git bundle")
                    await _copy_to_host(source, remote, bundle)
                local = LocalEnvironment(str(local_root))
                try:
                    git = (
                        f"GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null "
                        f"git -c core.hooksPath=/dev/null -C {shlex.quote(str(local_root))}"
                    )
                    _complete(await local.exec_cmd(
                        f"{git} init --quiet --object-format={shlex.quote(object_format)}", timeout=900,
                    ), "Docker private repository initialization")
                    shallow = _complete(await source.exec_cmd(
                        f"git -C {shlex.quote(source_root)} rev-parse --is-shallow-repository",
                    ), "Docker source shallow history").strip()
                    if shallow == "true":
                        shallow_path = _complete(await source.exec_cmd(
                            f"git -C {shlex.quote(source_root)} rev-parse --path-format=absolute --git-path shallow",
                        ), "Docker source shallow boundary").removesuffix("\n")
                        await _copy_to_host(source, shallow_path, local_root / ".git" / "shallow")
                    command = (
                        f"{git} fetch --quiet --tags {shlex.quote(str(bundle))} HEAD && "
                        f"{git} reset --mixed --quiet FETCH_HEAD"
                    )
                    _complete(await local.exec_cmd(command, timeout=900), "Docker private repository metadata")
                finally:
                    await local.cleanup()
                bundle.unlink()
        else:
            await await_owned_operation(asyncio.to_thread(_remove_marker, contents), propagate_cancellation=True)
            local = LocalEnvironment(str(contents))
            try:
                git = (
                    "GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null "
                    f"git -c core.hooksPath=/dev/null -C {shlex.quote(str(contents))}"
                )
                _complete(await local.exec_cmd(
                    f"{git} init --quiet && {git} add --force --all && "
                    f"{git} -c user.name='OpenCollab Agent' -c user.email=agent@opencollab.invalid "
                    "commit --quiet --allow-empty --no-verify -m 'Initial workspace'",
                    timeout=900,
                ), "Docker directory snapshot")
            finally:
                await local.cleanup()
        yield contents, prefix
    finally:
        await await_owned_operation(
            asyncio.to_thread(shutil.rmtree, directory), propagate_cancellation=True,
        )


async def _set_docker_workspace_owner(target: DockerEnvironment, container: str) -> None:
    identity = _complete(await target.exec_cmd("id -u; id -g"), "Docker workspace user").splitlines()
    if len(identity) != 2 or any(not item.isdecimal() for item in identity):
        raise RuntimeError("Docker workspace user identity is incomplete")
    # Archive transport can retain host IDs. Assign the private copy to the
    # configured image user before Git checks its ownership.
    ownership = await target._docker(
        "exec", "--user", "0", "--", container, "chown", "-Rh", ":".join(identity), "--", target.workspace,
        timeout=900,
    )
    if ownership.returncode or ownership.stdout_dropped_bytes or ownership.stderr_dropped_bytes:
        raise OSError("Docker isolated workspace ownership could not be assigned")


@asynccontextmanager
async def _docker_runtime_image(source: DockerEnvironment, image: str) -> AsyncIterator[None]:
    source._ensure_active()
    container = source._container_id
    if container is None or source.container_reference is not None:
        raise ValueError("A runtime image requires an active owned agent container")
    failure = None
    try:
        # Docker commits the writable layer without the bound workspace.
        committed = await await_owned_operation(
            source._docker("commit", "--", container, image, timeout=900),
            propagate_cancellation=True,
        )
        _complete(committed.to_exec_result(), "Docker runtime image snapshot")
        yield
    except BaseException as exc:
        failure = exc
        raise
    finally:
        try:
            removed = await await_owned_operation(
                source._docker("image", "rm", "--", image), propagate_cancellation=failure is None,
            )
            if not removed.returncode or b"No such image" not in removed.stderr:
                _complete(removed.to_exec_result(), "Docker runtime image cleanup")
        except Exception as exc:
            if failure is None:
                raise
            add_exception_note(failure, f"Docker runtime image cleanup failed ({exc})")


@dataclass(frozen=True)
class _EvaluationWorkspaceArchive:
    file: BinaryIO
    candidate: PurePosixPath
    deferred_program: str | None = None
    index_moves: tuple[tuple[PurePosixPath, PurePosixPath], ...] = ()
    git_worktrees: tuple[tuple[PurePosixPath, PurePosixPath], ...] = ()


async def _refresh_workspace_indexes(
    target: DockerEnvironment, container: str, git_worktrees: tuple[tuple[PurePosixPath, PurePosixPath], ...],
) -> None:
    if not git_worktrees:
        return
    commands = [
        "command -v git >/dev/null 2>&1 || exit 0",
        "unset " + " ".join(_GIT_LOCATION_ENV),
        "export GIT_NO_LAZY_FETCH=1 GIT_ALLOW_PROTOCOL='' GIT_OPTIONAL_LOCKS=1 "
        "GIT_TERMINAL_PROMPT=0 GIT_NO_REPLACE_OBJECTS=1",
    ]
    root = PurePosixPath(target.workspace)
    for checkout, admin in git_worktrees:
        worktree, gitdir = str(root / checkout), str(root / admin)
        index = shlex.quote(posixpath.join(gitdir, "index"))
        refresh = shlex.join(_evaluation_git_refresh(gitdir, worktree, "/dev/null"))
        commands.extend((
            f"if [ -f {index} ] && [ ! -L {index} ]; then",
            f"    (cd {shlex.quote(worktree)} && {refresh}) >/dev/null 2>&1 || :",
            "fi",
        ))
    script = os.fsencode("\n".join(commands) + "\n")
    result = await target._docker(
        "exec", "-i", "-w", target.workspace, "--", container, "sh", "-es",
        timeout=DOCKER_CONTROL_TIMEOUT_SECONDS, input_bytes=script,
    )
    _complete(result.to_exec_result(), "Docker evaluation index refresh")


async def _import_workspace_archive(target: DockerEnvironment, archive: _EvaluationWorkspaceArchive) -> None:
    workspace = target.workspace
    container = await target.setup()
    if target.host_workspace is not None:
        raise ValueError("Workspace archive replacement requires an owned container without host mounts")
    quoted = shlex.quote(workspace)
    prepared = await target._docker(
        "exec", "--user", "0", "--", container, "sh", "-ec",
        f"if [ -L {quoted} ]; then rm -- {quoted}; fi; "
        f"mkdir -p -- {quoted} && find {quoted} -mindepth 1 -maxdepth 1 -exec rm -rf -- {{}} +",
    )
    _complete(prepared.to_exec_result(), "Docker private workspace preparation")
    copied = await target._docker("cp", "--", "-", f"{container}:{workspace}", timeout=900, input_file=archive.file)
    _complete(copied.to_exec_result(), "Docker workspace archive import")
    await _set_docker_workspace_owner(target, container)
    if archive.deferred_program is not None:
        destination = await target._resolve_write_target(posixpath.join(workspace, archive.candidate.as_posix()))
        filename = shlex.quote(destination)
        program = shlex.quote(posixpath.join(workspace, archive.deferred_program))
        staged = await target._docker(
            "exec", "--user", "0", "--", container, "sh", "-ec",
            f"mkdir -p -- {shlex.quote(posixpath.dirname(destination))} && "
            f"rm -f -- {filename} && mv -- {program} {filename}",
        )
        _complete(staged.to_exec_result(), "Docker candidate placement")
    if archive.index_moves:
        root = PurePosixPath(workspace)
        commands = []
        for actual, indexed in archive.index_moves:
            source, destination = shlex.quote(str(root / actual)), shlex.quote(str(root / indexed))
            expected = shlex.quote(actual.name + ".")
            commands.extend((
                f'[ "$(readlink -n -- {destination} && printf .)" = {expected} ]',
                f"rm -- {destination}",
                f"mv -- {source} {destination}",
                f"ln -s -- {shlex.quote(indexed.name)} {source}",
            ))
        moved = await target._docker(
            "exec", "-i", "--user", "0", "--", container, "sh", "-es",
            input_bytes=os.fsencode("\n".join(commands) + "\n"),
        )
        _complete(moved.to_exec_result(), "Docker tracked workspace spelling placement")
    if archive.deferred_program is not None or archive.index_moves:
        # Candidate placement and spelling projection can create new entries.
        await _set_docker_workspace_owner(target, container)
    await _refresh_workspace_indexes(target, container, archive.git_worktrees)


def _evaluation_git() -> tuple[list[str], dict[str, str]] | None:
    git_path = shutil.which("git")
    if git_path is None:
        return None
    return [git_path, "--no-optional-locks", "-c", "core.fsmonitor=false"], _evaluation_git_environment()


def _evaluation_index_paths(
    command: list[str], env: dict[str, str], snapshot: str, checkout: PurePosixPath,
) -> Iterator[tuple[PurePosixPath, str]]:
    tracked = subprocess.run(
        [*command, "ls-files", "--cached", "-z"],
        env={**env, "GIT_INDEX_FILE": snapshot}, capture_output=True,
    )
    if not tracked.returncode:
        for name in tracked.stdout.split(b"\0"):
            if name:
                yield checkout, os.fsdecode(name)


def _add_evaluation_index(
    archive: tarfile.TarFile, source: Path, filename: str, workspace: Path, checkout: Path,
    indexed_paths: list[tuple[PurePosixPath, str]],
) -> bool:
    if source.is_symlink() or not source.is_file():
        return False
    command = _evaluation_git()
    if command is None:
        return False
    git, env = command
    base = [*git, "-C", os.fspath(checkout)]
    if sys.platform != "darwin":
        compatibility = subprocess.run(
            [*base, "config", "--type=bool", "--get-regexp", r"^core\.(ignorecase|precomposeunicode)$"],
            env=env, capture_output=True,
        )
        if not any(line.endswith(b" true") for line in compatibility.stdout.splitlines()):
            return False
    member = archive.gettarinfo(os.fspath(source), filename)
    if member is None:
        return False
    if not member.isreg():
        archive.addfile(member)
        return True

    # Read the same index that enters the archive even if Git replaces the live index.
    with source.open("rb") as original, tempfile.NamedTemporaryFile() as snapshot:
        shutil.copyfileobj(original, snapshot)
        member.size = snapshot.tell()
        snapshot.seek(0)
        archive.addfile(member, snapshot)
        parent = PurePosixPath(checkout.relative_to(workspace).as_posix())
        indexed_paths.extend(_evaluation_index_paths(base, env, snapshot.name, parent))
    return True


def _worktree_root_objects(git: list[str], env: dict[str, str], gitdir: Path) -> bytes:
    root_refs = subprocess.run(
        [*git, "for-each-ref", "--include-root-refs", "--format=%(objectname)",
         "HEAD", "*_HEAD", "AUTO_MERGE", "MERGE_AUTOSTASH", "BISECT_EXPECTED_REV"],
        env=env, capture_output=True,
    )
    objects = set(root_refs.stdout.split()) if root_refs.returncode == 0 else set()
    # Older Git versions expose loose roots only. FETCH_HEAD and MERGE_HEAD can list several objects.
    for path in gitdir.iterdir():
        name = path.name
        if not (
            (name.isupper() and name.endswith("_HEAD"))
            or name in {"AUTO_MERGE", "MERGE_AUTOSTASH", "BISECT_EXPECTED_REV"}
        ):
            continue
        if path.is_symlink() or not path.is_file():
            continue
        for line in path.read_bytes().splitlines():
            fields = line.split(maxsplit=1)
            if fields and len(fields[0]) in {40, 64} and all(byte in b"0123456789abcdefABCDEF" for byte in fields[0]):
                objects.add(fields[0])
    return b"".join(oid + b"\n" for oid in sorted(objects))


@contextmanager
def _worktree_object_pack(
    gitdir: Path, checkout: Path, *, common: Path | None = None,
) -> Iterator[Path | None]:
    if not ((common or gitdir) / "objects" / "info" / "alternates").is_file():
        yield None
        return
    command = _evaluation_git()
    if command is None:
        yield None
        return
    base, env = command
    git = [*base, "-C", os.fspath(checkout)]
    with tempfile.TemporaryDirectory(prefix="opencollab-evaluation-git-") as directory, tempfile.TemporaryFile() as ids:
        roots = _worktree_root_objects(git, env, gitdir)
        for missing_options in ((), ("--missing=allow-promisor",)):
            if missing_options:
                ids.seek(0)
                ids.truncate()
            revisions = subprocess.run(
                [*git, "rev-list", "--objects", "--no-object-names", "--all", "--reflog",
                 "--indexed-objects", "--single-worktree", *missing_options, "--stdin"],
                input=roots, env=env, stdout=ids, stderr=subprocess.PIPE,
            )
            if not revisions.returncode:
                break
        else:
            # The original object store may be supplied by the evaluation image.
            yield None
            return
        ids.seek(0)
        subprocess.run(
            [*git, "pack-objects", "--quiet", os.path.join(directory, "pack")],
            env=env, check=True, stdin=ids, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        )
        if missing_options:
            for packfile in Path(directory).glob("*.pack"):
                packfile.with_suffix(".promisor").touch()
        yield Path(directory)


_UNARCHIVED_GIT_ENTRIES = {"commondir", "gitdir", "worktrees"}


def _add_git_admin_directory(
    archive: tarfile.TarFile, source: Path, name: PurePosixPath, *,
    configurations: Path, common_name: str | None = None, pack: Path | None = None,
    add_index: Callable[[Path, str], bool] | None = None,
) -> None:
    alternate_pointer = (name / "objects" / "info" / "alternates").as_posix()

    def unlocked(entry: tarfile.TarInfo) -> tarfile.TarInfo | None:
        return None if entry.name.endswith(".lock") or (pack is not None and entry.name == alternate_pointer) else entry

    archive.add(source, arcname=name.as_posix(), recursive=False)
    for entry in source.iterdir():
        if entry.name in _UNARCHIVED_GIT_ENTRIES:
            continue
        destination = (name / entry.name).as_posix()
        if entry.name == "index" and add_index is not None and add_index(entry, destination):
            continue
        if entry.name in {"config", "config.worktree"} and not entry.is_symlink() and entry.is_file():
            # Git discovers this private checkout at its relocated .git directory.
            projected = configurations / entry.name
            contents = (projected if projected.is_file() else entry).read_bytes()
            contents += b"\n[core]\n\tbare = false\n\tworktree = ..\n"
            member = archive.gettarinfo(os.fspath(entry), destination)
            member.type = tarfile.REGTYPE
            member.linkname = ""
            member.size = len(contents)
            archive.addfile(member, BytesIO(contents))
        else:
            archive.add(entry, arcname=destination, filter=unlocked)
    if common_name is not None:
        contents = os.fsencode(common_name) + b"\n"
        member = tarfile.TarInfo((name / "commondir").as_posix())
        member.size = len(contents)
        archive.addfile(member, BytesIO(contents))
    if pack is not None:
        for path in sorted(pack.iterdir()):
            archive.add(path, arcname=(name / "objects" / "pack" / path.name).as_posix(), recursive=False)


def _add_checkout_git(
    archive: tarfile.TarFile, workspace: Path, checkout: Path, gitdir: Path, name: PurePosixPath, *,
    exclude: Callable[[Path], bool], common: Path | None = None, pack: Path | None = None,
    indexed_paths: list[tuple[PurePosixPath, str]],
) -> None:
    common_name = f"oc-common-{uuid.uuid4().hex}" if common is not None else None
    with tempfile.TemporaryDirectory(prefix="opencollab-evaluation-config-") as directory:
        root = Path(directory)
        configurations = root.joinpath(*name.parts)
        admins = [(gitdir, configurations)]
        if common is not None and common_name is not None:
            admins.append((common, configurations / common_name))

        def archive_address(path: Path) -> Path | None:
            for source, target in admins:
                if path.is_relative_to(source):
                    relative = path.relative_to(source)
                    if relative.parts and relative.parts[0] in _UNARCHIVED_GIT_ENTRIES:
                        return None
                    if any(part.endswith(".lock") for part in relative.parts):
                        return None
                    return target / relative
            if path.is_relative_to(workspace):
                relative = path.relative_to(workspace)
                if not any(exclude(workspace.joinpath(*relative.parts[:count]))
                           for count in range(1, len(relative.parts) + 1)):
                    return root / relative
            return None

        def include_destination(path: Path) -> Path | None:
            if archive_address(path) is None:
                return None
            try:
                source = path.resolve(strict=True)
                return archive_address(source) if source.is_file() else None
            except (OSError, RuntimeError, ValueError):
                return None

        command = _evaluation_git()
        included = []
        if command is not None:
            for _, target in admins:
                target.mkdir(parents=True, exist_ok=True)
            included = project_git_configurations(
                admins, checkout, "..", include_destination=include_destination, command=command,
            )
        _add_git_admin_directory(
            archive, gitdir, name, configurations=configurations,
            common_name=common_name, pack=pack if common is None else None,
            add_index=lambda entry, filename: _add_evaluation_index(
                archive, entry, filename, workspace, checkout, indexed_paths,
            ),
        )
        if common is not None and common_name is not None:
            _add_git_admin_directory(
                archive, common, name / common_name, configurations=configurations / common_name, pack=pack,
            )
        for path in included:
            archive.add(path, arcname=path.relative_to(root).as_posix(), recursive=False)


def _registered_submodule(checkout: Path, gitdir: Path) -> bool:
    command = _evaluation_git()
    config = gitdir / "config"
    if command is None or config.is_symlink():
        return False
    git, env = command

    def read(*arguments: str) -> str:
        result = subprocess.run([*git, *arguments], env=env, capture_output=True)
        return os.fsdecode(result.stdout.removesuffix(b"\n")) if result.returncode == 0 else ""

    registered = read("-C", os.fspath(checkout), "rev-parse", "--show-superproject-working-tree")
    if not registered:
        return False
    worktree = read("config", "--file", os.fspath(config), "--no-includes", "--get", "core.worktree")
    if not worktree:
        return False
    try:
        if not (gitdir / worktree).samefile(checkout):
            return False
        arguments = ("-C", registered, "rev-parse", "--path-format=absolute")
        modules = read(*arguments, "--git-path", "modules")
        if modules and gitdir.is_relative_to(Path(modules).resolve()):
            return True
        common = read(*arguments, "--git-common-dir")
        return bool(common and gitdir.is_relative_to((Path(common) / "modules").resolve()))
    except (OSError, RuntimeError, ValueError):
        return False


def _add_worktree_metadata(
    archive: tarfile.TarFile, marker: Path, name: PurePosixPath, module_roots: set[Path],
    workspace: Path, execution_workspace: PurePosixPath, exclude: Callable[[Path], bool],
    indexed_paths: list[tuple[PurePosixPath, str]],
    git_worktrees: dict[PurePosixPath, PurePosixPath],
) -> bool:
    if marker.is_symlink() or not marker.is_file():
        return False
    prefix = b"gitdir: "
    pointer = marker.read_bytes().rstrip(b"\r\n")
    if not pointer.startswith(prefix) or pointer == prefix:
        return False
    gitpath = Path(os.fsdecode(pointer[len(prefix):]))
    try:
        gitdir = (marker.parent / gitpath).resolve()
    except (OSError, RuntimeError, ValueError):
        return False
    if not (gitdir / "HEAD").is_file():
        return False
    common_pointer = gitdir / "commondir"
    if not common_pointer.is_file():
        if not (
            any(gitdir.is_relative_to(root) for root in module_roots)
            or (name == PurePosixPath(".git") and _registered_submodule(marker.parent, gitdir))
        ):
            if not gitdir.is_relative_to(workspace) or os.path.lexists(common_pointer):
                return False
            admin = PurePosixPath(gitdir.relative_to(workspace).as_posix())
            if any(exclude(workspace / ancestor) for ancestor in (admin, *admin.parents) if ancestor.parts):
                return False
            git_worktrees[name.parent] = admin
            guest_pointer = execution_workspace / name.parent / gitpath.as_posix()
            if posixpath.normpath(guest_pointer.as_posix()) == (execution_workspace / admin).as_posix():
                return False
            relative = posixpath.relpath(admin.as_posix(), name.parent.as_posix())
            contents = prefix + os.fsencode(relative) + b"\n"
            member = archive.gettarinfo(os.fspath(marker), name.as_posix())
            member.type = tarfile.REGTYPE
            member.linkname = ""
            member.size = len(contents)
            archive.addfile(member, BytesIO(contents))
            return True
        module_roots.add(gitdir / "modules")
        with _worktree_object_pack(gitdir, marker.parent) as pack:
            _add_checkout_git(
                archive, workspace, marker.parent, gitdir, name,
                exclude=exclude, pack=pack, indexed_paths=indexed_paths,
            )
        git_worktrees[name.parent] = name
        return True
    # External metadata belongs to the checkout recorded by the Git worktree registration.
    registration = gitdir / "gitdir"
    if not registration.is_file():
        return False
    registered_marker = gitdir / os.fsdecode(registration.read_bytes().rstrip(b"\r\n"))
    try:
        common = (gitdir / os.fsdecode(common_pointer.read_bytes().rstrip(b"\r\n"))).resolve()
        if gitdir.parent != (common / "worktrees").resolve():
            return False
        if not registered_marker.samefile(marker):
            return False
    except (OSError, RuntimeError, ValueError):
        return False
    module_roots.update((gitdir / "modules", common / "modules"))
    with _worktree_object_pack(gitdir, marker.parent, common=common) as pack:
        _add_checkout_git(
            archive, workspace, marker.parent, gitdir, name, exclude=exclude, common=common, pack=pack,
            indexed_paths=indexed_paths,
        )
    git_worktrees[name.parent] = name
    return True


def _evaluation_workspace_archive(
    file: BinaryIO,
    workspace: Path,
    program: Path,
    candidate: PurePosixPath,
    *,
    execution_workspace: PurePosixPath,
    exclude: Callable[[Path], bool],
    add_files: Callable[[tarfile.TarFile], None] | None = None,
) -> _EvaluationWorkspaceArchive:
    if candidate.is_absolute() or not candidate.parts or ".." in candidate.parts:
        raise ValueError("The evaluation candidate must have a workspace-relative filename")
    directories: dict[Path, dict[str, Path]] = {}
    placement = _candidate_archive_path(workspace, candidate, directories)
    logical_candidate = placement if placement is not None else candidate
    parent = workspace / logical_candidate.parent
    if not program.is_file():
        raise ValueError("Evaluation requires an archived candidate file")
    # Keep a live candidate link when evaluating that directory entry itself.
    supplied = program.parent.resolve() / program.name
    if supplied != parent.resolve() / logical_candidate.name:
        requested = workspace / candidate
        if candidate == logical_candidate or supplied != requested.parent.resolve() / requested.name:
            program = program.resolve(strict=True)
    deferred = None
    if placement is None:
        deferred = f".oc-evaluation-program-{uuid.uuid4().hex}"
    destination = deferred or logical_candidate.as_posix()
    destination_path = workspace / destination

    def omitted(path: Path) -> bool:
        return path == destination_path or exclude(path)

    module_roots: set[Path] = set()
    git_directories: set[Path] = set()
    git_worktrees: dict[PurePosixPath, PurePosixPath] = {}
    indexed_paths: list[tuple[PurePosixPath, str]] = []
    with tarfile.open(fileobj=file, mode="w") as archive:
        for directory, folders, files in os.walk(workspace):
            current = Path(directory)
            folders[:] = [name for name in folders if not omitted(current / name)]
            for name in (*folders, *files):
                source = current / name
                relative = source.relative_to(workspace).as_posix()
                if omitted(source):
                    continue
                if name == ".git":
                    git_name = PurePosixPath(relative)
                    if name in folders and not source.is_symlink():
                        git_directories.add(source)
                        if not os.path.lexists(source / "commondir"):
                            git_worktrees[git_name.parent] = git_name
                    if (
                        name in folders and not source.is_symlink()
                        and (source / "objects" / "info" / "alternates").is_file()
                    ):
                        with _worktree_object_pack(source, current) as pack:
                            if pack is not None:
                                _add_checkout_git(
                                    archive, workspace, current, source, git_name, exclude=omitted, pack=pack,
                                    indexed_paths=indexed_paths,
                                )
                                folders.remove(name)
                                continue
                    if _add_worktree_metadata(
                        archive, source, git_name, module_roots, workspace, execution_workspace,
                        omitted, indexed_paths, git_worktrees,
                    ):
                        continue
                if name == "index" and current in git_directories and _add_evaluation_index(
                    archive, source, relative, workspace, current.parent, indexed_paths,
                ):
                    continue
                archive.add(source, arcname=relative, recursive=False)
        archive.add(program, arcname=destination, recursive=False)
        write_candidate, index_moves = _preserve_archive_spellings(
            archive, workspace, execution_workspace, candidate, placement, directories,
            tuple(indexed_paths),
        )
        if add_files is not None:
            add_files(archive)
        regular_files = {
            entry.name: entry.isreg() for entry in archive.getmembers()
            if entry.name.endswith(("/HEAD", "/index"))
        } if git_worktrees else {}
        refresh = tuple(
            (checkout, admin) for checkout, admin in git_worktrees.items()
            if all(regular_files.get((admin / entry).as_posix()) for entry in ("HEAD", "index"))
        )
    file.seek(0)
    return _EvaluationWorkspaceArchive(file, write_candidate, deferred, index_moves, refresh)


@asynccontextmanager
async def _open_docker_workspace_archive(
    target: DockerEnvironment,
    workspace_root: Path,
    program: Path,
    candidate: PurePosixPath,
    *,
    exclude: Callable[[Path], bool],
    add_files: Callable[[tarfile.TarFile], None] | None = None,
    source: DockerEnvironment | None = None,
) -> AsyncIterator[DockerEnvironment]:
    if target is source or target._container_id is not None or target._container_name is not None:
        raise ValueError("Evaluation requires a new owned Docker container")
    workspace = target.workspace
    if (
        target.container_reference is not None or target.host_workspace is not None or target._options.mounts
        or not workspace.startswith("/") or workspace.startswith("//")
        or workspace == "/" or posixpath.normpath(workspace) != workspace
    ):
        raise ValueError("Workspace archive replacement requires an owned container without host mounts")
    with tempfile.TemporaryFile() as file:
        archive = await await_owned_operation(
            asyncio.to_thread(
                _evaluation_workspace_archive, file, workspace_root, program, candidate,
                execution_workspace=PurePosixPath(workspace), exclude=exclude, add_files=add_files,
            ),
            propagate_cancellation=True,
        )
        runtime = _docker_runtime_image(source, target._image) if source is not None else nullcontext()
        async with runtime:
            failure: BaseException | None = None
            try:
                try:
                    await _import_workspace_archive(target, archive)
                finally:
                    file.close()
                yield target
            except BaseException as exc:
                failure = exc
                raise
            finally:
                try:
                    await await_owned_operation(target.cleanup(), propagate_cancellation=failure is None)
                except Exception as exc:
                    if failure is None:
                        raise
                    add_exception_note(failure, f"Evaluation workspace cleanup failed ({exc})")


async def _import_snapshot(source: Any, target: DockerEnvironment | VMEnvironment) -> str:
    async with _snapshot_contents(source) as (contents, prefix):
        if isinstance(target, VMEnvironment):
            await target.copy_from_host(contents, target.workspace, directory=True)
            return posixpath.normpath(posixpath.join(target.workspace, prefix))
        container = await target.setup()
        _complete(await target.exec_cmd(f"mkdir -p -- {shlex.quote(target.workspace)}"), "Docker workspace directory")
        copied = await target._docker("cp", "--", str(contents) + "/.", f"{container}:{target.workspace}", timeout=900)
        if copied.returncode or copied.stdout_dropped_bytes or copied.stderr_dropped_bytes:
            raise OSError("Docker isolated workspace import failed")
        await _set_docker_workspace_owner(target, container)
        return posixpath.normpath(posixpath.join(target.workspace, prefix))
