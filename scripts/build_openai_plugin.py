"""Build the ZIP to upload at https://platform.openai.com/plugins (docs/DEPLOY.md).

    python3 scripts/build_openai_plugin.py

The manifests are in openai-plugin/. The skill and the logo are the repository's own, shared
with the other plugins, so they are copied in here. Writes dist/agentack-openai-plugin.zip.
"""

from __future__ import annotations

import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "dist" / "agentack-openai-plugin.zip"
FILES = {
    "plugin.json": "openai-plugin/plugin.json",
    "mcp.json": "openai-plugin/mcp.json",
    "assets/logo.png": "assets/logo.png",
    "skills/agentack-publish/SKILL.md": "skills/agentack-publish/SKILL.md",
}


def build(out: Path = OUT) -> Path:
    out.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as package:
        for name, source in FILES.items():
            package.write(ROOT / source, name)
    return out


if __name__ == "__main__":
    print(build())
