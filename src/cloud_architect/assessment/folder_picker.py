"""Open the native macOS folder chooser for the local Streamlit app."""

import subprocess
from pathlib import Path

SCRIPT = """
on run argv
    try
        set startingFolder to (POSIX file (item 1 of argv)) as alias
        set selectedFolder to choose folder with prompt "Choose a CloudArchitect workspace" default location startingFolder
        return POSIX path of selectedFolder
    on error number -128
        return ""
    end try
end run
"""


def pick_folder(starting_folder: Path) -> Path | None:
    result = subprocess.run(
        ["/usr/bin/osascript", "-e", SCRIPT, str(starting_folder)],
        capture_output=True, text=True, timeout=120, check=False,
    )
    if result.returncode:
        raise RuntimeError("macOS could not open the folder chooser.")
    selected = result.stdout.rstrip("\r\n")
    return Path(selected) if selected else None
