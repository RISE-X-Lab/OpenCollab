from __future__ import annotations

import asyncio
import os
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path, PurePosixPath

from opencollab.adapters._docker_snapshot import _evaluation_workspace_archive, _open_docker_workspace_archive
from opencollab.adapters.env import DockerEnvironment
from opencollab.application.async_timeout import await_owned_operation
from opencollab.application.ports import EnvironmentPort


@asynccontextmanager
async def docker_evaluation_workspace(
    workspace: str | os.PathLike[str],
    archived_program: str | os.PathLike[str],
    candidate_file: str | os.PathLike[str],
    *,
    image: str | None = None,
    source: EnvironmentPort | None = None,
    execution_workspace: str | None = None,
) -> AsyncIterator[tuple[EnvironmentPort, str]]:
    """Open a private copy at the evaluation process's original absolute workspace path.

    Provide an image for a local checkout or an owned Docker source with the
    checkout bind-mounted. A Docker source supplies its runtime dependencies.
    The context yields the environment and the archived candidate's guest path.
    """
    from opencollab.builtin_workflows.reconstruct import CANDIDATES_DIR, _is_evaluation_artifact

    root = Path(workspace).resolve(strict=True)
    if not root.is_dir():
        raise NotADirectoryError(root)
    candidate = PurePosixPath(candidate_file)
    docker_source: DockerEnvironment | None = None
    if source is None:
        if image is None:
            raise ValueError("A local evaluation requires a Docker image")
        guest = execution_workspace if execution_workspace is not None else str(root)
        target = DockerEnvironment(image=image, workspace=guest)
    else:
        if (
            image is not None or not isinstance(source, DockerEnvironment) or source.host_workspace is None
            or Path(source.host_workspace).resolve() != root
            or source.container_reference is not None or source._container_id is None
            or (execution_workspace is not None and execution_workspace != source.workspace)
        ):
            raise ValueError("Evaluation requires an owned Docker source mounted at the supplied workspace")
        if source._options.mounts:
            raise ValueError("Evaluation source dependencies must reside in the container or its workspace")
        docker_source = source
        guest = source.workspace
        target = DockerEnvironment(
            image=f"opencollab-reconstruct:{uuid.uuid4().hex}", workspace=guest, options=source._options,
        )

    def excluded(path: Path) -> bool:
        relative = path.relative_to(root)
        return (
            relative.parts[0] == CANDIDATES_DIR or _is_evaluation_artifact(path)
            or (".git" in relative.parts and path.suffix == ".lock")
        )

    archive = await await_owned_operation(
        asyncio.to_thread(_evaluation_workspace_archive, root, Path(archived_program), candidate, exclude=excluded),
        propagate_cancellation=True,
    )
    async with _open_docker_workspace_archive(target, archive, source=docker_source) as environment:
        yield environment, (PurePosixPath(guest) / candidate).as_posix()
