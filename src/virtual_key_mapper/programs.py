"""Finding the programs vkm starts, such as git, ssh and the tools."""

import os
import shutil


def find_program(name: str) -> str | None:
    """The full path of a program on PATH, or None.

    Windows looks in the current folder before PATH when a program is started by its bare name, and so does
    ``shutil.which``. A repository could then run its own ``git.exe``, so only absolute PATH entries count there.
    """
    if os.name != "nt":
        return shutil.which(name)
    suffixes = [suffix for suffix in os.environ.get("PATHEXT", ".COM;.EXE;.BAT;.CMD").split(os.pathsep) if suffix]
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        folder = entry.strip('"')
        if not os.path.isabs(folder):
            continue
        for suffix in suffixes:
            candidate = os.path.join(folder, name + suffix)
            if os.path.isfile(candidate):
                return candidate
    return None
