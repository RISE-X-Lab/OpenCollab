from __future__ import annotations

import tarfile
from collections.abc import Iterable
from pathlib import Path, PurePosixPath

from opencollab._path_spelling import _directory_entry


def _candidate_archive_path(
    workspace: Path, candidate: PurePosixPath, directories: dict[Path, dict[str, Path]],
) -> PurePosixPath | None:
    entry = workspace
    for part in candidate.parts:
        if entry.is_symlink():
            return None
        entry = _directory_entry(entry / part, directories)
    return PurePosixPath(entry.relative_to(workspace).as_posix())


def _indexed_spelling_moves(
    workspace: Path,
    indexed: Iterable[tuple[PurePosixPath, str]],
    members: dict[PurePosixPath, tarfile.TarInfo],
    folders: set[PurePosixPath],
    directories: dict[Path, dict[str, Path]],
) -> tuple[tuple[PurePosixPath, PurePosixPath], ...]:
    expected: dict[PurePosixPath, set[str]] = {}
    exact: list[tuple[PurePosixPath, PurePosixPath]] = []
    for checkout, name in indexed:
        indexed_name = checkout / name
        if indexed_name in members:
            exact.append((checkout, indexed_name))
            continue
        parent = checkout
        entries = []
        for component in PurePosixPath(name).parts:
            if parent not in folders:
                break
            actual = _directory_entry(workspace / parent / component, directories)
            entry = PurePosixPath(actual.relative_to(workspace).as_posix())
            if entry not in members:
                break
            entries.append((entry, component))
            parent = entry
        else:
            for entry, component in entries:
                expected.setdefault(entry, set()).add(component)

    if not expected:
        return ()
    for checkout, entry in exact:
        while entry != checkout:
            if entry in expected:
                expected[entry].add(entry.name)
            entry = entry.parent

    moves = []
    for entry, spellings in expected.items():
        if len(spellings) == 1 and entry.name not in spellings:
            indexed_name = entry.with_name(next(iter(spellings)))
            if indexed_name not in members:
                moves.append((entry, indexed_name))
    return tuple(sorted(moves, key=lambda move: (-len(move[0].parts), move[0])))


def _preserve_archive_spellings(
    archive: tarfile.TarFile,
    workspace: Path,
    guest: PurePosixPath,
    candidate: PurePosixPath,
    placement: PurePosixPath | None,
    directories: dict[Path, dict[str, Path]],
    indexed_paths: tuple[tuple[PurePosixPath, str], ...] = (),
) -> tuple[PurePosixPath, tuple[tuple[PurePosixPath, PurePosixPath], ...]]:
    links = [
        member for member in archive.getmembers()
        if member.issym() and ".git" not in PurePosixPath(member.name).parts
    ]
    if not links and placement == candidate:
        if not indexed_paths:
            return candidate, ()
        archived_names = {member.name for member in archive.getmembers()}
        if all(
            (f"{checkout.as_posix()}/{name}" if checkout.parts else name) in archived_names
            for checkout, name in indexed_paths
        ):
            return candidate, ()

    root = PurePosixPath()
    members = {PurePosixPath(member.name): member for member in archive.getmembers()}
    folders = {path for path, member in members.items() if member.isdir()}
    folders.add(root)
    if placement is not None:
        folders.update(placement.parents)
    aliases: dict[PurePosixPath, PurePosixPath] = {}

    def target(parent: PurePosixPath, pointer: str) -> tuple[PurePosixPath, PurePosixPath] | None:
        if not pointer.startswith("/"):
            return parent, PurePosixPath(pointer)
        target_path = PurePosixPath("/" + pointer.lstrip("/"))
        if target_path.is_relative_to(guest):
            return root, target_path.relative_to(guest)
        return None

    def resolve(
        parent: PurePosixPath,
        path: PurePosixPath,
        observed: dict[PurePosixPath, PurePosixPath],
        *,
        followed: frozenset[PurePosixPath] = frozenset(),
        place_candidate: bool = False,
    ) -> PurePosixPath | None:
        for index, name in enumerate(path.parts):
            if parent not in folders:
                return None
            if name == "..":
                if parent == root:
                    return None
                parent = parent.parent
                continue
            requested = entry = parent / name
            if ".git" in entry.parts:
                return None
            if requested not in members and requested not in folders:
                source = workspace / requested
                actual = _directory_entry(source, directories)
                entry = PurePosixPath(actual.relative_to(workspace).as_posix())
                if ".git" in entry.parts or (entry not in members and entry not in folders):
                    if place_candidate:
                        return parent.joinpath(*path.parts[index:])
                    return None
                observed[requested] = entry
            member = members.get(entry)
            last = index == len(path.parts) - 1
            if member is None or not member.issym() or (place_candidate and last):
                parent = entry
                continue
            pointer = target(entry.parent, member.linkname)
            if pointer is None or entry in followed or len(followed) == 40:
                return None
            resolved = resolve(*pointer, observed, followed=followed | {entry})
            if resolved is None:
                return None
            parent = resolved
        return parent

    for member in links:
        name = PurePosixPath(member.name)
        pointer = target(name.parent, member.linkname)
        if pointer is None:
            continue
        observed: dict[PurePosixPath, PurePosixPath] = {}
        if resolve(*pointer, observed, followed=frozenset({name})) is not None:
            aliases.update(observed)
    observed = {}
    destination = resolve(root, candidate, observed, place_candidate=True)
    if destination is not None:
        aliases.update(observed)

    moves = tuple(
        (entry, indexed) for entry, indexed in _indexed_spelling_moves(
            workspace, indexed_paths, members, folders, directories,
        ) if aliases.get(indexed, entry) == entry
    )
    aliases.update((indexed, entry) for entry, indexed in moves)

    # Recreate only spellings observed on the source filesystem. Tracked link
    # bytes keep pointing to the same document or directory.
    for requested, entry in aliases.items():
        link = tarfile.TarInfo(requested.as_posix())
        link.type = tarfile.SYMTYPE
        link.mode = 0o777
        link.linkname = entry.name
        archive.addfile(link)
    write_candidate = destination if destination is not None and observed else candidate
    return write_candidate, moves
