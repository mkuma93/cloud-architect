from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class WorkspaceSession:
    root: Path | None
    goal: str
    constraints: str = ""
    greenfield: bool = False


@dataclass(frozen=True)
class WorkspaceFile:
    path: Path
    source: str
    category: str


@dataclass(frozen=True)
class WorkspaceFigure:
    reference: str
    page: int
    caption: str
    # Page-relative (left, top, right, bottom), measured from the top left.
    bounds: tuple[float, float, float, float]
    fingerprint: str | None = None


def open_workspace(
    folder: str | None,
    goal: str,
    constraints: str = "",
    *,
    greenfield: bool = False,
) -> WorkspaceSession:
    folder = (folder or "").strip()
    goal = goal.strip()

    if not folder and not greenfield:
        raise ValueError("Enter a workspace folder path.")
    if not goal:
        raise ValueError("Enter an assessment goal.")

    root = Path(folder).expanduser().resolve() if folder else None
    if root is not None and not root.is_dir():
        raise ValueError(f"Workspace folder does not exist: {root}")

    return WorkspaceSession(
        root=root,
        goal=goal,
        constraints=constraints.strip(),
        greenfield=greenfield,
    )
