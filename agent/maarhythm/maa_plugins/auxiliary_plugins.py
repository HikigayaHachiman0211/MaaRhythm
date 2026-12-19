"""Windows companion apps for hololive Dreams."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import webbrowser
from typing import Any

from maarhythm.maa_plugins.runtime import CustomAction, register_custom_action


HOLODORI_AUTO_RELEASES = "https://github.com/harrykuang-dev/Holodori-Auto/releases/latest"


def launch_holodori_auto(root: Path, *, platform: str | None = None) -> str:
    """Launch the bundled upstream helper, or open its official download page."""
    if (platform or os.name) != "nt":
        return "unsupported_platform"
    executable = root / "Holodori-Auto" / "Holodori-Auto.exe"
    if executable.is_file():
        subprocess.Popen([str(executable)], cwd=str(executable.parent), close_fds=True)
        return "launched"
    webbrowser.open(HOLODORI_AUTO_RELEASES)
    return "download_page_opened"


@register_custom_action("maarhythm_launch_holodori_auto")
class LaunchHolodoriAutoAction(CustomAction):
    """Open the five-feature Windows companion from the desktop resource pack."""

    def run(self, context: Any, argv: Any) -> bool:
        result = launch_holodori_auto(Path.cwd())
        print(f"[MaaRhythm Holodori-Auto] {result}", flush=True)
        return result != "unsupported_platform"
