#!/usr/bin/env python
"""Static site builder for blood2oo1.github.io.

    python build.py                    build everything that is out of date
    python build.py pages              only the plain pages
    python build.py fractals           only one gallery
    python build.py fractals:21        only one album of a gallery
    python build.py kaleo_help         only one copied folder
    python build.py --force ...        rebuild the HTML even if up to date
    python build.py --force-images ... also re-encode every image and cover
    python build.py --dry-run ...      only print what would be done
    python build.py --serve            build, then serve the site on localhost

Configuration lives in site.toml, templates in templates/, raw sources in
content/ (not in git). An output is rebuilt when it is missing, older than
one of its inputs, or when the settings that produced it changed.
"""

from __future__ import annotations

import argparse
import filecmp
import hashlib
import http.server
import json
import os
import shutil
import socketserver
import sys
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

try:
    import tomllib
except ModuleNotFoundError:  # Python < 3.11
    import tomli as tomllib

from jinja2 import Environment, FileSystemLoader, StrictUndefined
from PIL import Image

ROOT = Path(__file__).resolve().parent
CONFIG_FILE = ROOT / "site.toml"
TEMPLATES = ROOT / "templates"
STATE_FILE = ROOT / ".build" / "state.json"
SOURCE_EXTS = {".png", ".jpg", ".jpeg"}


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------

@dataclass
class Ctx:
    force: bool
    force_images: bool
    dry_run: bool
    state: dict
    changed: int = 0

    def stale(self, output: Path, inputs: list[Path], key: str | None = None,
              fingerprint: str | None = None) -> bool:
        """True if `output` must be rebuilt. Keyed outputs are images."""
        forced = self.force_images if key is not None else self.force
        if forced or not output.exists():
            return True
        # A recorded fingerprint that differs means the settings changed.
        # No record yet (e.g. outputs from before this script): trust mtimes.
        if key is not None and key in self.state and self.state[key] != fingerprint:
            return True
        out_time = output.stat().st_mtime
        if any(p.stat().st_mtime > out_time for p in inputs):
            return True
        if key is not None and not self.dry_run:
            self.state[key] = fingerprint
        return False

    def note(self, action: str, path: Path) -> None:
        self.changed += 1
        prefix = "would " if self.dry_run else ""
        print(f"  {prefix}{action}: {path.relative_to(ROOT).as_posix()}")


def fingerprint(obj) -> str:
    return hashlib.sha1(json.dumps(obj, sort_keys=True).encode()).hexdigest()[:12]


def rel_root(output_file: Path) -> str:
    """Relative URL prefix from an output file back to the site root."""
    depth = len(output_file.relative_to(ROOT).parts) - 1
    return "../" * depth


def template_deps() -> list[Path]:
    """Inputs of every generated HTML page (templates may include each other)."""
    return list(TEMPLATES.rglob("*.html")) + [CONFIG_FILE, Path(__file__)]


def write_text(ctx: Ctx, path: Path, text: str) -> None:
    data = text.replace("\n", os.linesep).encode("utf-8")  # native line endings, like git checkout
    if path.exists() and path.read_bytes() == data:
        path.touch()  # content identical: just mark as up to date
        return
    ctx.note("write", path)
    if not ctx.dry_run:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)


def render(env: Environment, name: str, output: Path, **values) -> str:
    values.setdefault("root", rel_root(output))
    values["generated_from"] = f"templates/{name}"
    return env.get_template(name).render(**values)


# --------------------------------------------------------------------------
# Pages
# --------------------------------------------------------------------------

def build_pages(ctx: Ctx, env: Environment, config: dict, only: str | None) -> None:
    site = config.get("site", {})
    for name, page in config.get("pages", {}).items():
        if only and only != name:
            continue
        output = ROOT / page["output"]
        if not ctx.stale(output, template_deps()):
            continue
        html = render(env, page["template"], output, site=site,
                      title=page["title"], hits=page.get("hits", False))
        write_text(ctx, output, html)


# --------------------------------------------------------------------------
# Galleries
# --------------------------------------------------------------------------

def square_crop(img: Image.Image, size: int) -> Image.Image:
    w, h = img.size
    side = min(w, h)
    left, top = (w - side) // 2, (h - side) // 2
    return img.crop((left, top, left + side, top + side)).resize((size, size), Image.LANCZOS)


def add_border(img: Image.Image, border: int, color=(0, 0, 0)) -> Image.Image:
    w, h = img.size
    framed = Image.new("RGB", (w + 2 * border, h + 2 * border), color)
    framed.paste(img, (border, border))
    return framed


def make_cover(sources: list[Path], out: Path, size: int, quality: int) -> None:
    """Big square crop of the first image, up to 3 small ones on the right."""
    cover = square_crop(Image.open(sources[0]).convert("RGB"), size)
    small = round(size * 150 / 512)
    gap = round(size * 20 / 512)
    for i, src in enumerate(sources[1:4]):
        thumb = add_border(square_crop(Image.open(src).convert("RGB"), small), 4)
        cover.paste(thumb, (size - small - gap, i * (small + gap) + 8))
    cover.save(out, "JPEG", quality=quality)


def resize_to_width(img: Image.Image, width: int) -> Image.Image:
    if width and img.width > width:
        return img.resize((width, round(img.height * width / img.width)), Image.LANCZOS)
    return img


def build_album(ctx: Ctx, gal: dict, src_dir: Path, out_dir: Path) -> dict | None:
    sources = sorted(p for p in src_dir.iterdir() if p.suffix.lower() in SOURCE_EXTS)
    if not sources:
        print(f"  warning: empty album {src_dir.relative_to(ROOT).as_posix()}")
        return None

    meta = {}
    meta_file = src_dir / "album.toml"
    if meta_file.exists():
        meta = tomllib.loads(meta_file.read_text(encoding="utf-8"))

    images_dir = out_dir / "images"
    img_params = {k: gal[k] for k in ("jpg_quality", "max_width", "thumb_width")}
    img_fp = fingerprint(img_params)
    expected = set()
    images = []

    for src in sources:
        full = images_dir / f"{src.stem}.jpg"
        tn = images_dir / f"{src.stem}_tn.jpg"
        expected.update({full.name, tn.name})
        images.append({"full": f"images/{full.name}", "thumb": f"images/{tn.name}"})
        key = f"img:{full.relative_to(ROOT).as_posix()}"
        if ctx.stale(full, [src], key, img_fp) or ctx.stale(tn, [src], key, img_fp):
            ctx.note("image", full)
            if not ctx.dry_run:
                images_dir.mkdir(parents=True, exist_ok=True)
                img = Image.open(src).convert("RGB")
                resize_to_width(img, gal["max_width"]).save(full, "JPEG", quality=gal["jpg_quality"])
                resize_to_width(img, gal["thumb_width"]).save(tn, "JPEG", quality=gal["jpg_quality"])
                ctx.state[key] = img_fp

    # Images that no longer have a source
    if images_dir.exists():
        for f in sorted(images_dir.iterdir()):
            if f.name not in expected:
                ctx.note("delete orphan", f)
                if not ctx.dry_run:
                    f.unlink()

    cover = out_dir / "tn.jpg"
    cover_fp = fingerprint([gal["cover_size"], gal["cover_quality"], [s.name for s in sources[:4]]])
    cover_key = f"cover:{cover.relative_to(ROOT).as_posix()}"
    if ctx.stale(cover, sources[:4], cover_key, cover_fp):
        ctx.note("cover", cover)
        if not ctx.dry_run:
            out_dir.mkdir(parents=True, exist_ok=True)
            make_cover(sources[:4], cover, gal["cover_size"], gal["cover_quality"])
            ctx.state[cover_key] = cover_fp

    return {
        "name": src_dir.name,
        "title": meta.get("title", src_dir.name),
        "description": meta.get("description", gal["album_description"]),
        "images": images,
        "meta_file": meta_file if meta_file.exists() else None,
    }


def build_gallery(ctx: Ctx, env: Environment, config: dict, name: str, only_album: str | None) -> None:
    gal = config["galleries"][name]
    site = config.get("site", {})
    src_root = ROOT / gal["source"]
    out_root = ROOT / gal["output"]
    if not src_root.is_dir():
        print(f"  error: source folder missing: {gal['source']}")
        return

    album_dirs = sorted((d for d in src_root.iterdir() if d.is_dir()), key=lambda d: d.name, reverse=True)
    check_duplicate_names(album_dirs)
    if out_root.is_dir():
        names = {d.name for d in album_dirs}
        for d in sorted(out_root.iterdir()):
            if d.is_dir() and d.name not in names:
                print(f"  warning: {d.relative_to(ROOT).as_posix()} has no source album; delete it by hand if unwanted")

    albums = []
    for d in album_dirs:
        out_dir = out_root / d.name
        if only_album and d.name != only_album:
            # still needed for the index page, but don't touch its files
            sources = [p for p in d.iterdir() if p.suffix.lower() in SOURCE_EXTS]
            albums.append({"name": d.name, "title": d.name, "images": sources, "skip": True})
            continue
        album = build_album(ctx, gal, d, out_dir)
        if not album:
            continue
        albums.append(album)
        page = out_dir / "index.html"
        deps = template_deps() + ([album["meta_file"]] if album["meta_file"] else [])
        if ctx.stale(page, deps + [d]):
            write_text(ctx, page, render(env, "album.html", page, site=site, gallery=gal,
                                         album=album, title=album["title"], hits=False))

    if only_album and only_album not in {a["name"] for a in albums}:
        print(f"  error: no album '{only_album}' in {gal['source']}")
        return

    index = out_root / "index.html"
    index_deps = template_deps() + [src_root] + album_dirs
    if ctx.stale(index, index_deps):
        cards = [{"name": a["name"], "title": a["title"] if not a.get("skip") else load_title(src_root / a["name"]),
                  "count": len(a["images"])} for a in albums]
        write_text(ctx, index, render(env, "gallery_index.html", index, site=site, gallery=gal,
                                      albums=cards, title=gal["title"], hits=gal.get("hits", False)))


def load_title(album_dir: Path) -> str:
    meta_file = album_dir / "album.toml"
    if meta_file.exists():
        return tomllib.loads(meta_file.read_text(encoding="utf-8")).get("title", album_dir.name)
    return album_dir.name


def check_duplicate_names(album_dirs: list[Path]) -> None:
    seen = defaultdict(list)
    for d in album_dirs:
        for p in d.iterdir():
            if p.suffix.lower() in SOURCE_EXTS:
                seen[p.stem].append(d.name)
    for stem, dirs in sorted(seen.items()):
        if len(dirs) > 1:
            print(f"  warning: {stem} is in several albums: {', '.join(sorted(dirs))}")


# --------------------------------------------------------------------------
# Copies: mirror a folder from outside the repo (e.g. the Kaleo2 help)
# --------------------------------------------------------------------------

def build_copy(ctx: Ctx, config: dict, name: str) -> None:
    """Make `output` an exact mirror of `source`: copy new/changed files,
    delete files that are no longer in the source."""
    spec = config["copies"][name]
    src_root = Path(spec["source"])
    if not src_root.is_absolute():
        src_root = ROOT / src_root
    out_root = (ROOT / spec["output"]).resolve()
    src_root = src_root.resolve()
    # Safety: the source is read-only for us. Only ever write inside the repo,
    # and never where the output could overlap the source.
    if (ROOT not in out_root.parents
            or out_root == src_root or src_root in out_root.parents or out_root in src_root.parents):
        print(f"  error: refusing to mirror {src_root} -> {out_root} (output must be inside the repo and apart from the source)")
        return
    if not src_root.is_dir():
        print(f"  warning: source folder missing, skipped: {spec['source']}")
        return

    wanted = set()
    for src in sorted(src_root.rglob("*")):
        if not src.is_file():
            continue
        rel = src.relative_to(src_root)
        wanted.add(rel)
        dst = out_root / rel
        if not ctx.force and dst.exists() and filecmp.cmp(src, dst, shallow=False):
            continue
        ctx.note("copy", dst)
        if not ctx.dry_run:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)

    if out_root.is_dir():
        for dst in sorted(out_root.rglob("*"), reverse=True):
            rel = dst.relative_to(out_root)
            if dst.is_file() and rel not in wanted:
                ctx.note("delete", dst)
                if not ctx.dry_run:
                    dst.unlink()
            elif dst.is_dir() and not ctx.dry_run and not any(dst.iterdir()):
                dst.rmdir()


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------

def serve(port: int) -> None:
    os.chdir(ROOT)
    handler = http.server.SimpleHTTPRequestHandler
    with socketserver.TCPServer(("127.0.0.1", port), handler) as httpd:
        print(f"Serving http://localhost:{port}/  (Ctrl+C to stop)")
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            pass


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("targets", nargs="*", help="pages[:name], <gallery>[:album], <copy>; default: everything")
    ap.add_argument("--force", action="store_true", help="rebuild the HTML even if up to date")
    ap.add_argument("--force-images", action="store_true", help="also re-encode all images and covers")
    ap.add_argument("--dry-run", action="store_true", help="only print what would be done")
    ap.add_argument("--serve", action="store_true", help="serve the site after building")
    ap.add_argument("--port", type=int, default=8000)
    args = ap.parse_args()

    config = tomllib.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    galleries = config.get("galleries", {})
    copies = config.get("copies", {})
    env = Environment(loader=FileSystemLoader(TEMPLATES), autoescape=True,
                      undefined=StrictUndefined, trim_blocks=True, lstrip_blocks=True,
                      keep_trailing_newline=True)

    state = json.loads(STATE_FILE.read_text()) if STATE_FILE.exists() else {}
    ctx = Ctx(force=args.force or args.force_images, force_images=args.force_images, dry_run=args.dry_run, state=state)

    targets = args.targets or ["pages", *galleries, *copies]
    for target in targets:
        name, _, sub = target.partition(":")
        print(f"[{target}]")
        if name == "pages":
            build_pages(ctx, env, config, sub or None)
        elif name in galleries:
            build_gallery(ctx, env, config, name, sub or None)
        elif name in copies:
            build_copy(ctx, config, name)
        else:
            print(f"  error: unknown target '{name}' (known: pages, {', '.join([*galleries, *copies])})")
            return 1

    if not ctx.dry_run:
        STATE_FILE.parent.mkdir(exist_ok=True)
        STATE_FILE.write_text(json.dumps(state, indent=1, sort_keys=True))
    print(f"{'Would change' if ctx.dry_run else 'Changed'} {ctx.changed} file(s).")

    if args.serve:
        serve(args.port)
    return 0


if __name__ == "__main__":
    sys.exit(main())
