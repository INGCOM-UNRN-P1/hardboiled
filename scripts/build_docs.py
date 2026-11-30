"""Prepara las fuentes del sitio de documentación (GitHub Pages).

`MANUAL.md` vive en la raíz y las guías en `docs/`, con enlaces pensados para
leerse en GitHub. Este script copia esos archivos a `build/docs-src/` con la
estructura que espera MkDocs y reescribe los enlaces relativos:

- `MANUAL.md` pasa a ser `index.md`.
- Los enlaces a otras páginas del sitio apuntan a su nueva ubicación.
- Los enlaces a archivos que no forman parte del sitio (README, tests, código)
  apuntan al repositorio en GitHub.

Uso:

    uv run --group docs python scripts/build_docs.py
    uv run --group docs mkdocs serve    # o `mkdocs build --strict` para generar build/site
"""

from __future__ import annotations

import posixpath
import re
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "build" / "docs-src"
REPO_URL = "https://github.com/INGCOM-UNRN-P1/hardboiled/blob/main/"

# Ruta en el repositorio -> ruta en el sitio.
PAGES = {
    "MANUAL.md": "index.md",
    "docs/panel_web.md": "panel_web.md",
    "docs/hardline.md": "hardline.md",
    "docs/rendimiento.md": "rendimiento.md",
}
# Directorios que se copian tal cual (se sirven como archivos descargables).
ASSETS = {"docs/examples": "examples"}

LINK = re.compile(r"\]\(([^)\s]+)\)")


def site_target(repo_path: str) -> str | None:
    """Devuelve la ruta en el sitio de un archivo del repositorio, si se publica."""
    if repo_path in PAGES:
        return PAGES[repo_path]
    for src, dst in ASSETS.items():
        if repo_path.startswith(src + "/"):
            return dst + repo_path[len(src) :]
    return None


def rewrite_links(text: str, source: str, dest: str) -> str:
    source_dir = posixpath.dirname(source)
    dest_dir = posixpath.dirname(dest)

    def replace(match: re.Match[str]) -> str:
        target = match.group(1)
        if target.startswith(("#", "http://", "https://", "mailto:")):
            return match.group(0)
        path, sep, anchor = target.partition("#")
        repo_path = posixpath.normpath(posixpath.join(source_dir, path))
        published = site_target(repo_path)
        if published is None:
            new = REPO_URL + repo_path
        else:
            new = posixpath.relpath(published, dest_dir or ".")
        return f"]({new}{sep}{anchor})"

    return LINK.sub(replace, text)


def main() -> None:
    if OUT.exists():
        shutil.rmtree(OUT)
    OUT.mkdir(parents=True)
    for source, dest in PAGES.items():
        text = (ROOT / source).read_text(encoding="utf-8")
        target = OUT / dest
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(rewrite_links(text, source, dest), encoding="utf-8")
    for source, dest in ASSETS.items():
        shutil.copytree(ROOT / source, OUT / dest)
    print(f"Fuentes del sitio en {OUT.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
