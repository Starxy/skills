#!/usr/bin/env python3
"""Detect version-locked arXiv identifiers and safely fetch/extract official TeX sources.

Python 3.10+, standard library only (optionally uses `pdftotext` if on PATH).
Outputs a single UTF-8 JSON object to stdout.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import urllib.error
import urllib.request
import zlib
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath


MAX_ARCHIVE_MEMBERS = 2000
MAX_UNCOMPRESSED_BYTES = 500 * 1024 * 1024  # 500 MB
NESTED_ARCHIVE_EXTS = (".tar", ".tgz", ".tar.gz", ".gz", ".zip", ".bz2", ".xz")

LEGACY_TEX_PACKAGES = (
    "inputenc",
    "fontenc",
    "helvet",
    "times",
    "mathptmx",
    "palatino",
    "newtxtext",
    "lmodern",
    "pslatex",
)

FIGURE_EXTS = {".pdf", ".eps", ".png", ".jpg", ".jpeg", ".svg", ".tif", ".tiff"}

# Modern: YYMM.NNNN or YYMM.NNNNN with optional vN
MODERN_ID_CORE = r"(?:0[7-9]|[1-9][0-9])(?:0[1-9]|1[0-2])\.\d{4,5}"
# Legacy: archive[.SC]/YYMMNNN with optional vN
LEGACY_ID_CORE = r"[a-z-]+(?:\.[A-Z]{2})?/\d{7}"
ARXIV_ID_PAT = rf"(?P<base>{MODERN_ID_CORE}|{LEGACY_ID_CORE})(?P<ver>v\d+)?"

URL_ARXIV_RE = re.compile(
    rf"(?:https?://)?(?:(?:www\.|export\.)?arxiv\.org/(?:abs|pdf|e-print|src|html)/|"
    rf"ar5iv\.labs\.arxiv\.org/html/){ARXIV_ID_PAT}(?:\.pdf)?(?=$|[/?#\s)\]>.,;\"'])",
    re.IGNORECASE,
)
DOI_ARXIV_RE = re.compile(
    rf"(?:https?://(?:dx\.)?doi\.org/|doi:\s*)?10\.48550/arXiv\.{ARXIV_ID_PAT}(?=$|[/?#\s)\]>.,;\"'])",
    re.IGNORECASE,
)
STAMP_ARXIV_RE = re.compile(
    rf"\barXiv\s*:\s*{ARXIV_ID_PAT}(?=$|[\s\[\]()<>.,;\"'/])",
    re.IGNORECASE,
)
BARE_ARXIV_RE = re.compile(rf"^\s*(?:arXiv\s*:\s*)?{ARXIV_ID_PAT}(?:\.pdf)?\s*$", re.IGNORECASE)


def normalize_id(base: str, ver: str | None) -> tuple[str, str | None]:
    if "/" in base:
        arch, num = base.split("/", 1)
        if "." in arch:
            prefix, sub = arch.split(".", 1)
            base_norm = f"{prefix.lower()}.{sub.upper()}/{num}"
        else:
            base_norm = f"{arch.lower()}/{num}"
    else:
        base_norm = base
    ver_norm = ver.lower() if ver else None
    return base_norm, ver_norm


def extract_ids_from_string(value: str, origin: str, allow_bare: bool = False) -> list[dict]:
    found: list[dict] = []
    seen: set[tuple[str, str | None]] = set()

    def record(m: re.Match[str]) -> None:
        base, ver = normalize_id(m.group("base"), m.group("ver"))
        key = (base, ver)
        if key not in seen:
            seen.add(key)
            found.append({"base_id": base, "version": ver, "origin": origin, "matched": m.group(0)})

    for pattern in (DOI_ARXIV_RE, URL_ARXIV_RE, STAMP_ARXIV_RE):
        for m in pattern.finditer(value):
            record(m)

    if allow_bare and not found:
        m = BARE_ARXIV_RE.match(value)
        if m:
            record(m)

    return found


def extract_pdf_first_pages_text(pdf_path: Path) -> tuple[str, list[str]]:
    methods: list[str] = []
    chunks: list[str] = []

    pdftotext = shutil.which("pdftotext")
    if pdftotext:
        try:
            proc = subprocess.run(
                [pdftotext, "-f", "1", "-l", "2", str(pdf_path), "-"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=20,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout:
                chunks.append(proc.stdout)
                methods.append("pdftotext")
        except (OSError, subprocess.TimeoutExpired):
            pass

    # Pure-Python fallback: scan raw bytes and FlateDecode streams in the leading portion of PDF.
    if not chunks:
        try:
            raw = pdf_path.read_bytes()[: 1024 * 1024]
            chunks.append(raw.decode("latin-1", errors="ignore"))
            for m in re.finditer(rb"stream\r?\n(.*?)\r?\nendstream", raw, re.DOTALL):
                body = m.group(1)
                if len(body) > 256 * 1024:
                    continue
                try:
                    dec = zlib.decompress(body)
                    chunks.append(dec.decode("latin-1", errors="ignore"))
                except zlib.error:
                    continue
            methods.append("pdf_stream_fallback")
        except OSError:
            pass

    return "\n".join(chunks), methods


def resolve_candidates(candidates: list[dict]) -> dict:
    if not candidates:
        return {"ok": True, "status": "not_arxiv", "tex_available": False}

    base_ids = sorted({c["base_id"] for c in candidates})
    if len(base_ids) > 1:
        return {
            "ok": False,
            "status": "id_conflict",
            "tex_available": False,
            "error": f"Conflicting arXiv base IDs detected: {', '.join(base_ids)}",
            "candidates": candidates,
        }

    base_id = base_ids[0]
    explicit_versions = sorted({c["version"] for c in candidates if c["version"]})
    if len(explicit_versions) > 1:
        return {
            "ok": False,
            "status": "version_conflict",
            "tex_available": False,
            "base_id": base_id,
            "error": f"Conflicting arXiv versions detected: {', '.join(explicit_versions)}. Refuse to mix versions silently.",
            "candidates": candidates,
        }

    locked_version = explicit_versions[0] if explicit_versions else None
    version_sources = [c["origin"] for c in candidates if c["version"] == locked_version] if locked_version else []
    resolved_id = f"{base_id}{locked_version}" if locked_version else base_id
    return {
        "ok": True,
        "status": "detected",
        "base_id": base_id,
        "locked_version": locked_version,
        "version_sources": version_sources,
        "resolved_id": resolved_id,
        "eprint_url": f"https://arxiv.org/e-print/{resolved_id}",
        "candidates": candidates,
    }


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def validate_tar_member_name(name: str, target_root: Path) -> Path:
    if not name or "\x00" in name:
        raise ValueError(f"Empty or NUL-containing archive member name: {name!r}")
    normalized = name.replace("\\", "/")
    if normalized.startswith("/") or re.match(r"^[A-Za-z]:", normalized):
        raise ValueError(f"Absolute or drive-prefixed archive path rejected: {name!r}")
    posix = PurePosixPath(normalized)
    parts = [p for p in posix.parts if p not in ("", ".")]
    if not parts:
        return target_root
    if any(p == ".." for p in parts):
        raise ValueError(f"Parent traversal path rejected: {name!r}")
    dest = target_root.joinpath(*parts)
    resolved_root = target_root.resolve()
    resolved_dest = dest.resolve()
    if resolved_dest != resolved_root and not resolved_dest.is_relative_to(resolved_root):
        raise ValueError(f"Archive path escapes target root: {name!r}")
    return dest


def audit_and_read_tar(raw_bytes: bytes, target_root: Path) -> tuple[list[tuple[str, bytes]], list[str]]:
    members_data: list[tuple[str, bytes]] = []
    nested_archives: list[str] = []
    seen_casefold: set[str] = set()
    total_size = 0

    with tarfile.open(fileobj=io.BytesIO(raw_bytes), mode="r:*") as tf:
        infos = tf.getmembers()
        if len(infos) > MAX_ARCHIVE_MEMBERS:
            raise ValueError(f"Archive has {len(infos)} members (limit {MAX_ARCHIVE_MEMBERS}).")

        for info in infos:
            if info.issym() or info.islnk():
                raise ValueError(f"Symlink/hardlink member rejected: {info.name!r}")
            if info.isdev() or info.ischr() or info.isblk() or info.isfifo():
                raise ValueError(f"Device/FIFO member rejected: {info.name!r}")
            if not (info.isfile() or info.isdir()):
                raise ValueError(f"Unsupported archive member type rejected: {info.name!r}")

            dest = validate_tar_member_name(info.name, target_root)
            if info.isdir():
                continue

            if info.size < 0:
                raise ValueError(f"Negative member size rejected: {info.name!r}")
            total_size += info.size
            if total_size > MAX_UNCOMPRESSED_BYTES:
                raise ValueError(f"Archive uncompressed size exceeds limit ({MAX_UNCOMPRESSED_BYTES} bytes).")

            rel = dest.relative_to(target_root).as_posix()
            cf = rel.casefold()
            if cf in seen_casefold:
                raise ValueError(f"Duplicate or case-colliding archive target rejected: {rel!r}")
            seen_casefold.add(cf)

            extracted = tf.extractfile(info)
            if extracted is None:
                raise ValueError(f"Unable to read regular file member: {info.name!r}")
            payload = extracted.read()
            if len(payload) > MAX_UNCOMPRESSED_BYTES:
                raise ValueError(f"Decompressed member exceeds size limit: {rel!r}")

            lower = rel.lower()
            if any(lower.endswith(ext) for ext in NESTED_ARCHIVE_EXTS):
                nested_archives.append(rel)

            members_data.append((rel, payload))

    if not members_data:
        raise ValueError("Archive contains no extractable files.")
    return members_data, sorted(nested_archives)


def classify_and_unpack(raw_bytes: bytes, target_root: Path) -> tuple[str, list[tuple[str, bytes]], list[str]]:
    if raw_bytes.startswith(b"%PDF-"):
        return "pdf_only", [], []
    head_lower = raw_bytes[:512].lstrip().lower()
    if head_lower.startswith(b"<!doctype html") or head_lower.startswith(b"<html"):
        return "html_error", [], []

    # Try tar / tar.gz / tar.bz2 / tar.xz first.
    try:
        files, nested = audit_and_read_tar(raw_bytes, target_root)
        ext = "tar.gz" if raw_bytes[:2] == b"\x1f\x8b" else "tar"
        return ext, files, nested
    except tarfile.ReadError:
        pass

    # Fallback: single gzipped TeX file.
    if raw_bytes[:2] == b"\x1f\x8b":
        try:
            dec = gzip.decompress(raw_bytes)
            if len(dec) > MAX_UNCOMPRESSED_BYTES:
                raise ValueError("Decompressed single file exceeds size limit.")
            if dec.startswith(b"%PDF-"):
                return "pdf_only", [], []
            sample = dec[:4096].decode("latin-1", errors="ignore")
            if "\\documentclass" in sample or "\\documentstyle" in sample or "\\input" in sample:
                return "tex.gz", [("main.tex", dec)], []
        except (OSError, EOFError, zlib.error):
            pass

    # Plain uncompressed single TeX file.
    sample = raw_bytes[:4096].decode("latin-1", errors="ignore")
    if "\\documentclass" in sample or "\\documentstyle" in sample:
        return "tex", [("main.tex", raw_bytes)], []

    return "unknown", [], []


def strip_tex_comments(text: str) -> str:
    out_lines: list[str] = []
    for line in text.splitlines():
        m = re.search(r"(?<!\\)(?:\\\\)*%", line)
        out_lines.append(line[: m.start()] if m else line)
    return "\n".join(out_lines)


def inspect_tex_project(work_dir: Path) -> dict:
    readme_meta: dict | None = None
    readme_toplevel: list[str] = []
    readme_ignored: set[str] = set()
    readme_compiler: str | None = None

    readme_json = work_dir / "00README.json"
    if readme_json.is_file():
        try:
            readme_meta = json.loads(readme_json.read_text(encoding="utf-8", errors="replace"))
            proc = readme_meta.get("process") if isinstance(readme_meta, dict) else None
            if isinstance(proc, dict):
                readme_compiler = proc.get("compiler")
            sources = readme_meta.get("sources") if isinstance(readme_meta, dict) else None
            if isinstance(sources, list):
                for entry in sources:
                    if not isinstance(entry, dict):
                        continue
                    fname = str(entry.get("filename") or "").replace("\\", "/")
                    usage = str(entry.get("usage") or "").lower()
                    if usage == "toplevel" and fname:
                        readme_toplevel.append(fname)
                    elif usage == "ignore" and fname:
                        readme_ignored.add(fname)
        except json.JSONDecodeError:
            readme_meta = None

    tex_files: list[str] = []
    bib_files: list[str] = []
    bbl_files: list[str] = []
    figure_files: list[str] = []
    included_targets: set[str] = set()
    doc_roots: list[str] = []
    legacy_pkgs: set[str] = set()
    bib_commands: list[str] = []

    for root, dirs, files in os.walk(work_dir):
        dirs[:] = [d for d in dirs if d != "arxiv_original"]
        for fn in sorted(files):
            full = Path(root) / fn
            rel = full.relative_to(work_dir).as_posix()
            ext = full.suffix.lower()
            if ext == ".tex":
                tex_files.append(rel)
            elif ext == ".bib":
                bib_files.append(rel)
            elif ext == ".bbl":
                bbl_files.append(rel)
            elif ext in FIGURE_EXTS:
                figure_files.append(rel)

            if ext in {".tex", ".sty", ".cls"}:
                content = strip_tex_comments(full.read_text(encoding="utf-8", errors="replace"))
                if ext == ".tex":
                    has_docclass = bool(re.search(r"\\documentclass\b", content))
                    has_begindoc = bool(re.search(r"\\begin\{document\}", content))
                    if has_docclass and has_begindoc:
                        doc_roots.append(rel)
                    for m in re.finditer(r"\\(?:input|include|subfile)\s*\{([^}]+)\}", content):
                        raw_tgt = m.group(1).strip().replace("\\", "/")
                        candidates = [raw_tgt] if raw_tgt.endswith(".tex") else [raw_tgt + ".tex", raw_tgt]
                        parent_dir = Path(rel).parent
                        for cand in candidates:
                            p1 = (parent_dir / cand).as_posix()
                            included_targets.add(cand)
                            included_targets.add(p1)
                    for m in re.finditer(r"\\(?:bibliography|addbibresource)\s*\{([^}]+)\}", content):
                        bib_commands.append(m.group(1).strip())

                for m in re.finditer(r"\\(?:usepackage|RequirePackage)(?:\[[^\]]*\])?\{([^}]+)\}", content):
                    for pkg in m.group(1).split(","):
                        pkg_name = pkg.strip()
                        if pkg_name in LEGACY_TEX_PACKAGES:
                            legacy_pkgs.add(pkg_name)

    non_included_roots = [r for r in doc_roots if r not in included_targets]
    entrypoints: list[str] = []
    for cand in readme_toplevel:
        if cand in tex_files and cand not in entrypoints:
            entrypoints.append(cand)
    for cand in non_included_roots:
        if cand not in entrypoints:
            entrypoints.append(cand)
    if not entrypoints:
        for cand in doc_roots:
            if cand not in entrypoints:
                entrypoints.append(cand)

    prebuilt_bbl_only = bool(bbl_files and not bib_files)
    readme_ignores_bbl = any(b in readme_ignored for b in bbl_files)
    notes: list[str] = []
    if prebuilt_bbl_only:
        notes.append(
            "Prebuilt .bbl found with no .bib file: do not run bibtex/biber; compile main TeX directly to preserve .bbl."
        )
    if readme_ignores_bbl and prebuilt_bbl_only:
        notes.append(
            "00README.json marks .bbl as 'ignore'; remove that ignore entry in the working root 00README.json when switching compiler."
        )

    return {
        "entrypoints": entrypoints,
        "tex_files": sorted(tex_files),
        "bibliography": {
            "bib_files": sorted(bib_files),
            "bbl_files": sorted(bbl_files),
            "commands": sorted(set(bib_commands)),
            "prebuilt_bbl_only": prebuilt_bbl_only,
            "readme_ignores_bbl": readme_ignores_bbl,
        },
        "readme_compiler": readme_compiler,
        "legacy_tex_packages": sorted(legacy_pkgs),
        "figure_files": sorted(figure_files),
        "notes": notes,
    }


def download_eprint(url: str, timeout: int) -> tuple[bytes | None, int | None, str | None]:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "paper-translate-arxiv-fetcher/1.0 (+https://arxiv.org)",
            "Accept": "*/*",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            return resp.read(), status, None
    except urllib.error.HTTPError as exc:
        return None, exc.code, f"HTTP {exc.code}: {exc.reason}"
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return None, None, str(exc)


def run(args: argparse.Namespace) -> tuple[dict, int]:
    candidates: list[dict] = []
    sources_checked: list[str] = []

    if args.arxiv:
        sources_checked.append("arxiv")
        candidates.extend(extract_ids_from_string(args.arxiv, "arxiv", allow_bare=True))
    if args.doi:
        sources_checked.append("doi")
        candidates.extend(extract_ids_from_string(args.doi, "doi", allow_bare=False))
    if args.url:
        sources_checked.append("url")
        candidates.extend(extract_ids_from_string(args.url, "url", allow_bare=False))
    if args.text:
        sources_checked.append("text")
        candidates.extend(extract_ids_from_string(args.text, "text", allow_bare=False))

    pdf_methods: list[str] = []
    if args.pdf:
        pdf_path = Path(args.pdf).expanduser().resolve()
        if not pdf_path.is_file():
            return {"ok": False, "status": "pdf_not_found", "error": f"PDF file not found: {pdf_path}"}, 1
        sources_checked.append("pdf")
        pdf_text, pdf_methods = extract_pdf_first_pages_text(pdf_path)
        candidates.extend(extract_ids_from_string(pdf_text, "pdf_stamp", allow_bare=False))

    resolved = resolve_candidates(candidates)
    resolved["sources_checked"] = sources_checked
    if pdf_methods:
        resolved["pdf_inspection_methods"] = pdf_methods

    if not resolved["ok"]:
        return resolved, 1
    if resolved["status"] == "not_arxiv":
        return resolved, 0
    if args.detect_only or not args.out_dir:
        return resolved, 0

    out_dir = Path(args.out_dir).expanduser().resolve()
    if out_dir.exists():
        if not out_dir.is_dir():
            return {"ok": False, "status": "invalid_out_dir", "error": f"Not a directory: {out_dir}"}, 1
        if any(out_dir.iterdir()):
            return {
                "ok": False,
                "status": "non_empty_out_dir",
                "error": f"Target directory is not empty: {out_dir}. Provide a fresh directory.",
            }, 1

    raw_bytes, http_status, err = download_eprint(resolved["eprint_url"], args.timeout)
    if err is not None or raw_bytes is None:
        return {
            **resolved,
            "ok": True,
            "status": "unavailable",
            "tex_available": False,
            "http_status": http_status,
            "reason": err or "Download failed.",
        }, 0

    try:
        kind, files, nested_archives = classify_and_unpack(raw_bytes, out_dir)
    except ValueError as exc:
        return {
            **resolved,
            "ok": False,
            "status": "unsafe_archive",
            "tex_available": False,
            "error": str(exc),
        }, 1

    if kind == "pdf_only":
        return {
            **resolved,
            "ok": True,
            "status": "pdf_only",
            "tex_available": False,
            "reason": "arXiv submission contains PDF only (no TeX source).",
        }, 0
    if kind in {"html_error", "unknown"}:
        return {
            **resolved,
            "ok": True,
            "status": "unavailable",
            "tex_available": False,
            "reason": f"Unexpected arXiv response payload ({kind}).",
        }, 0

    orig_root = out_dir / "arxiv_original"
    orig_src = orig_root / "src"
    orig_src.mkdir(parents=True, exist_ok=True)

    safe_id = resolved["resolved_id"].replace("/", "_")
    archive_path = orig_root / f"arXiv-{safe_id}.{kind}"
    archive_path.write_bytes(raw_bytes)

    manifest_files: list[dict] = []
    for rel, payload in files:
        for base in (orig_src, out_dir):
            dest = base / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(payload)
        manifest_files.append({"path": rel, "bytes": len(payload), "sha256": sha256_bytes(payload)})

    manifest = {
        "resolved_id": resolved["resolved_id"],
        "base_id": resolved["base_id"],
        "locked_version": resolved["locked_version"],
        "eprint_url": resolved["eprint_url"],
        "fetched_at_utc": datetime.now(timezone.utc).isoformat(),
        "archive_filename": archive_path.name,
        "archive_bytes": len(raw_bytes),
        "archive_sha256": sha256_bytes(raw_bytes),
        "nested_archives": nested_archives,
        "files": manifest_files,
    }
    (orig_root / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    inventory = inspect_tex_project(out_dir)
    return {
        **resolved,
        "ok": True,
        "status": "extracted",
        "tex_available": True,
        "out_dir": str(out_dir),
        "orig_dir": str(orig_src),
        "archive_path": str(archive_path),
        "archive_bytes": len(raw_bytes),
        "file_count": len(manifest_files),
        "nested_archives": nested_archives,
        **inventory,
    }, 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--arxiv", help="arXiv identifier or URL (e.g. 2610.08927v1 or https://arxiv.org/abs/...).")
    p.add_argument("--doi", help="DOI string or URL (e.g. 10.48550/arXiv.2610.08927).")
    p.add_argument("--url", help="Paper URL (arXiv abs/pdf/e-print or doi.org).")
    p.add_argument("--text", help="Free-form citation or metadata text to scan for arXiv identifiers.")
    p.add_argument("--pdf", help="Local PDF path; inspects pages 1-2 for an arXiv:IDvN stamp.")
    p.add_argument("--out-dir", help="Fresh destination directory for working copy and arxiv_original/ copy.")
    p.add_argument("--detect-only", action="store_true", help="Detect and resolve ID/version without downloading.")
    p.add_argument("--timeout", type=int, default=30, help="HTTP download timeout in seconds (default: 30).")
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    result, code = run(args)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
