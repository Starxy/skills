#!/usr/bin/env python3
"""Deterministic pre-flight audit for translated Chinese TeX projects and compiled PDFs.

Python 3.10+, standard library only (optionally runs `pdfinfo`, `pdffonts`, `pdftotext` when on PATH).
Unrun checks are explicitly reported as `"not_run"`. Outputs a single UTF-8 JSON object to stdout.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path


SKIP_ENVS = ("verbatim", "Verbatim", "lstlisting", "minted", "thebibliography")
MATH_ENVS = ("equation", "equation*", "align", "align*", "gather", "gather*", "multline", "multline*", "eqnarray", "eqnarray*")
TABLE_ENVS = ("table", "table*", "longtable", "tabular", "tabularx", "dualversetable", "dualversetable*")
INLINE_BARE_URL_RE = re.compile(
    r"\\href\{https?://[^}]+\}\{(?:https?://|[A-Za-z0-9.-]+\.[A-Za-z]{2,}/)[^}]*\}|\\url\{https?://[^}]+\}"
)
FOOTNOTE_RE = re.compile(r"\\footnote(?:\[[^\]]*\])?\{[^{}]*(?:\{[^{}]*\}[^{}]*)*\}")
ENGLISH_STOPWORDS = {
    "the", "and", "of", "in", "to", "that", "is", "are", "for", "with",
    "as", "by", "on", "this", "we", "can", "from", "which", "or", "be",
    "was", "were", "has", "have", "an", "at", "it", "not", "their", "our",
}
PLACEHOLDER_RE = re.compile(
    r"(?:\b(?:TODO|TBD|FIXME)\b|\[待译\]|【待译】|\[待补\]|【待补】|\[略\]|【略】)"
)
HARDCODED_PATH_RE = re.compile(
    r"(?:(?<![A-Za-z0-9_])[A-Za-z]:\\(?![\s\"'])|(?<![A-Za-z0-9_])[A-Za-z]:/Users/|/Users/[^\s\"'{}]+|/home/[^\s\"'{}]+)"
)
CJK_RE = re.compile(r"[\u4e00-\u9fff]")


def file_hashes(path: Path) -> tuple[int, str, str]:
    md5 = hashlib.md5()
    sha256 = hashlib.sha256()
    size = 0
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            size += len(chunk)
            md5.update(chunk)
            sha256.update(chunk)
    return size, md5.hexdigest(), sha256.hexdigest()


def strip_comment(line: str) -> str:
    m = re.search(r"(?<!\\)(?:\\\\)*%", line)
    return line[: m.start()] if m else line


def strip_comments_preserve_lines(text: str) -> list[str]:
    return [strip_comment(line) for line in text.splitlines()]


def resolve_entrypoint(project_dir: Path, explicit: str | None) -> str | None:
    if explicit:
        return explicit.replace("\\", "/")
    readme = project_dir / "00README.json"
    if readme.is_file():
        try:
            meta = json.loads(readme.read_text(encoding="utf-8", errors="replace"))
            for item in meta.get("sources") or []:
                if isinstance(item, dict) and str(item.get("usage", "")).lower() == "toplevel":
                    fn = str(item.get("filename") or "").replace("\\", "/")
                    if fn and (project_dir / fn).is_file():
                        return fn
        except json.JSONDecodeError:
            pass

    roots: list[str] = []
    included: set[str] = set()
    for root, dirs, files in os.walk(project_dir):
        dirs[:] = [d for d in dirs if d != "arxiv_original"]
        for fn in sorted(files):
            if not fn.endswith(".tex"):
                continue
            full = Path(root) / fn
            rel = full.relative_to(project_dir).as_posix()
            text = "\n".join(strip_comments_preserve_lines(full.read_text(encoding="utf-8", errors="replace")))
            if re.search(r"\\documentclass\b", text) and re.search(r"\\begin\{document\}", text):
                roots.append(rel)
            for m in re.finditer(r"\\(?:input|include|subfile)\s*\{([^}]+)\}", text):
                tgt = m.group(1).strip().replace("\\", "/")
                for cand in ([tgt] if tgt.endswith(".tex") else [tgt + ".tex", tgt]):
                    included.add(cand)
                    included.add((Path(rel).parent / cand).as_posix())

    for r in roots:
        if r not in included:
            return r
    return roots[0] if roots else None


def collect_tex_files(base_dir: Path, exclude_orig: bool = True) -> list[Path]:
    out: list[Path] = []
    for root, dirs, files in os.walk(base_dir):
        if exclude_orig:
            dirs[:] = [d for d in dirs if d != "arxiv_original"]
        for fn in sorted(files):
            if fn.endswith(".tex"):
                out.append(Path(root) / fn)
    return out


def extract_braced_commands(text: str, cmd_names: tuple[str, ...]) -> list[tuple[str, int, str]]:
    """Find commands like \\textit{...} handling nested braces and tracking line numbers."""
    results: list[tuple[str, int, str]] = []
    pattern = re.compile(r"\\(" + "|".join(re.escape(c) for c in cmd_names) + r")\s*(?:\[[^\]]*\])?\s*\{")
    for m in pattern.finditer(text):
        cmd = m.group(1)
        start = m.end()
        depth = 1
        i = start
        n = len(text)
        while i < n and depth > 0:
            ch = text[i]
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
            i += 1
        if depth == 0:
            arg = text[start : i - 1]
            line_no = text.count("\n", 0, m.start()) + 1
            results.append((cmd, line_no, arg))
    return results


def mask_environments(lines: list[str], env_names: tuple[str, ...]) -> list[str]:
    out: list[str] = []
    active: str | None = None
    begin_re = re.compile(r"\\begin\{(" + "|".join(re.escape(e) for e in env_names) + r")\}")
    for line in lines:
        if active is not None:
            end_pat = f"\\end{{{active}}}"
            if end_pat in line:
                active = None
            out.append("")
            continue
        m = begin_re.search(line)
        if m:
            env = m.group(1)
            end_pat = f"\\end{{{env}}}"
            if end_pat in line[m.end() :]:
                out.append(line[: m.start()] + line[line.find(end_pat, m.end()) + len(end_pat) :])
            else:
                active = env
                out.append(line[: m.start()])
            continue
        out.append(line)
    return out


def extract_structure_metrics(base_dir: Path, exclude_orig: bool = True) -> dict:
    counts = {
        "tex_files": 0,
        "section": 0,
        "subsection": 0,
        "subsubsection": 0,
        "caption": 0,
        "figure": 0,
        "table": 0,
        "bibitem": 0,
    }
    labels: set[str] = set()
    cites: set[str] = set()

    for fpath in collect_tex_files(base_dir, exclude_orig=exclude_orig):
        counts["tex_files"] += 1
        raw = fpath.read_text(encoding="utf-8", errors="replace")
        clean_lines = mask_environments(strip_comments_preserve_lines(raw), SKIP_ENVS)
        clean = "\n".join(clean_lines)

        counts["section"] += len(re.findall(r"\\section\*?(?:\[[^\]]*\])?\{", clean))
        counts["subsection"] += len(re.findall(r"\\subsection\*?(?:\[[^\]]*\])?\{", clean))
        counts["subsubsection"] += len(re.findall(r"\\subsubsection\*?(?:\[[^\]]*\])?\{", clean))
        counts["caption"] += len(re.findall(r"\\caption\*?(?:\[[^\]]*\])?\{", clean))
        counts["figure"] += len(re.findall(r"\\begin\{figure\*?\}", clean))
        counts["table"] += len(re.findall(r"\\begin\{(?:table\*?|longtable|dualversetable\*?)\}", clean))

        for m in re.finditer(r"\\label\s*\{([^}]+)\}", clean):
            lbl = m.group(1).strip()
            if lbl:
                labels.add(lbl)
        for m in re.finditer(
            r"\\(?:cite|citep|citet|citealp|citealt|citeauthor|citeyear|parencite|textcite|autocite)\*?"
            r"(?:\s*\[[^\]]*\]){0,2}\s*\{([^}]+)\}",
            clean,
        ):
            for key in m.group(1).split(","):
                k = key.strip()
                if k:
                    cites.add(k)

    for root, dirs, files in os.walk(base_dir):
        if exclude_orig:
            dirs[:] = [d for d in dirs if d != "arxiv_original"]
        for fn in sorted(files):
            if fn.endswith(".bbl"):
                raw = (Path(root) / fn).read_text(encoding="utf-8", errors="replace")
                counts["bibitem"] += len(re.findall(r"\\bibitem\b", raw))

    return {"counts": counts, "labels": sorted(labels), "cites": sorted(cites)}


def check_original_copy(project_dir: Path, orig_dir: Path | None) -> dict:
    if orig_dir is None or not orig_dir.is_dir():
        return {"status": "not_run", "reason": "No original reference directory found."}

    manifest_path = orig_dir.parent / "manifest.json"
    if manifest_path.is_file():
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            return {"status": "fail", "error": f"Corrupt manifest.json: {exc}"}
        mismatches: list[dict] = []
        checked = 0
        for entry in manifest.get("files") or []:
            rel = entry["path"]
            fpath = orig_dir / rel
            if not fpath.is_file():
                mismatches.append({"path": rel, "issue": "missing"})
                continue
            size, _, sha = file_hashes(fpath)
            checked += 1
            if size != entry.get("bytes") or sha != entry.get("sha256"):
                mismatches.append({"path": rel, "issue": "modified", "expected_sha256": entry.get("sha256"), "actual_sha256": sha})
        return {
            "status": "fail" if mismatches else "pass",
            "checked_files": checked,
            "mismatches": mismatches,
        }

    file_count = sum(len(files) for _, _, files in os.walk(orig_dir))
    return {"status": "pass", "checked_files": file_count, "note": "manifest.json absent; verified directory presence only."}


def check_structure_parity(project_dir: Path, orig_dir: Path | None) -> dict:
    if orig_dir is None or not orig_dir.is_dir():
        return {"status": "not_run", "reason": "No original reference directory provided."}

    orig = extract_structure_metrics(orig_dir, exclude_orig=False)
    work = extract_structure_metrics(project_dir, exclude_orig=True)

    missing_labels = sorted(set(orig["labels"]) - set(work["labels"]))
    missing_cites = sorted(set(orig["cites"]) - set(work["cites"]))
    bibitem_dropped = orig["counts"]["bibitem"] > 0 and work["counts"]["bibitem"] < orig["counts"]["bibitem"]

    count_diffs = {
        k: {"orig": orig["counts"][k], "work": work["counts"][k]}
        for k in orig["counts"]
        if orig["counts"][k] != work["counts"][k]
    }

    failed = bool(missing_labels or missing_cites or bibitem_dropped)
    return {
        "status": "fail" if failed else "pass",
        "orig_counts": orig["counts"],
        "work_counts": work["counts"],
        "count_diffs": count_diffs,
        "missing_labels": missing_labels,
        "missing_cites": missing_cites,
        "bibitem_dropped": bibitem_dropped,
    }


def strip_non_prose_for_english_scan(text: str) -> str:
    # Remove inline math, URLs, code/texttt, paths, citations, labels, and TeX command names.
    s = re.sub(r"\$\$.*?\$\$", " ", text, flags=re.DOTALL)
    s = re.sub(r"(?<!\\)\\\[.*?\\\]", " ", s, flags=re.DOTALL)
    s = re.sub(r"(?<!\\)\$[^$\n]+\$", " ", s)
    s = re.sub(r"\\(?:texttt|url|href|includegraphics|label|ref|eqref|autoref|cref|cite\w*|bibliography|bibliographystyle|addbibresource|input|include)\*?(?:\[[^\]]*\])?\{[^}]*\}", " ", s)
    s = re.sub(r"\\[A-Za-z@]+\*?", " ", s)
    s = re.sub(r"[{}[\]~]", " ", s)
    return s


def check_tex_hygiene(project_dir: Path, strict_english: bool = False) -> dict:
    cjk_italic_hits: list[dict] = []
    cjk_emph_hits: list[dict] = []
    placeholder_hits: list[dict] = []
    hardcoded_paths: list[dict] = []
    english_prose_hits: list[dict] = []
    inline_bare_urls: list[dict] = []

    uses_unicode_engine = False
    emph_redefined = False
    has_bib = False
    bbl_files: list[str] = []

    for root, dirs, files in os.walk(project_dir):
        dirs[:] = [d for d in dirs if d != "arxiv_original"]
        for fn in sorted(files):
            full = Path(root) / fn
            rel = full.relative_to(project_dir).as_posix()
            ext = full.suffix.lower()
            if ext == ".bib":
                has_bib = True
                continue
            if ext == ".bbl":
                bbl_files.append(rel)
                continue
            if ext not in {".tex", ".sty", ".cls"} and fn != "00README.json":
                continue

            raw = full.read_text(encoding="utf-8", errors="replace")
            if fn == "00README.json":
                for idx, line in enumerate(raw.splitlines(), 1):
                    if HARDCODED_PATH_RE.search(line):
                        hardcoded_paths.append({"file": rel, "line": idx, "snippet": line.strip()[:120]})
                continue

            lines_no_comments = strip_comments_preserve_lines(raw)
            masked_lines = mask_environments(lines_no_comments, SKIP_ENVS)
            masked_text = "\n".join(masked_lines)

            if re.search(r"\\(?:usepackage|RequirePackage)(?:\[[^\]]*\])?\{[^}]*(?:fontspec|xeCJK|ctex|luatexja)", masked_text):
                uses_unicode_engine = True
            if re.search(r"\\(?:re)?newcommand\*?\{\\emph\}", masked_text) or re.search(r"\\DeclareTextFontCommand\{\\emph\}", masked_text):
                emph_redefined = True

            # Hardcoded paths & placeholders across all non-comment lines
            for idx, line in enumerate(masked_lines, 1):
                if HARDCODED_PATH_RE.search(line):
                    hardcoded_paths.append({"file": rel, "line": idx, "snippet": line.strip()[:120]})
                if ext == ".tex" and PLACEHOLDER_RE.search(line):
                    placeholder_hits.append({"file": rel, "line": idx, "snippet": line.strip()[:120]})

            if ext != ".tex":
                continue

            # CJK inside \textit / \textsl / \emph
            for cmd, line_no, arg in extract_braced_commands(masked_text, ("textit", "textsl", "emph")):
                if CJK_RE.search(arg):
                    item = {"file": rel, "line": line_no, "command": f"\\{cmd}", "snippet": arg.strip()[:100]}
                    if cmd in ("textit", "textsl"):
                        cjk_italic_hits.append(item)
                    else:
                        cjk_emph_hits.append(item)

            # Residual untranslated English prose check (skip preamble if \begin{document} present)
            body_lines = mask_environments(masked_lines, MATH_ENVS)
            start_line = 1
            for i, ln in enumerate(body_lines):
                if "\\begin{document}" in ln:
                    body_lines = body_lines[i + 1 :]
                    start_line = i + 2
                    break

            for offset, ln in enumerate(body_lines):
                if not ln.strip():
                    continue
                if re.match(r"^\s*\\(?:newcommand|renewcommand|def|Declare|setCJK|setmainfont|setsansfont|setmonofont|definecolor|hypersetup)\b", ln):
                    continue
                cleaned = strip_non_prose_for_english_scan(ln)
                if CJK_RE.search(cleaned):
                    # Check if a long pure-English sentence (>= 18 words) sits un-translated inside a mixed line
                    min_words = 18
                else:
                    min_words = 14
                for run_m in re.finditer(r"(?:[A-Za-z][A-Za-z0-9'-]*[\s,;:.()]*){" + str(min_words) + r",}", cleaned):
                    seg = run_m.group(0).strip()
                    words = re.findall(r"[A-Za-z]{2,}", seg)
                    stop_hits = sum(1 for w in words if w.lower() in ENGLISH_STOPWORDS)
                    if len(words) >= min_words and stop_hits >= 2:
                        english_prose_hits.append({"file": rel, "line": start_line + offset, "snippet": seg[:140]})
                        break

            # Non-blocking hint for bare URLs embedded inline inside CJK narrative sentences
            prose_url_lines = mask_environments(body_lines, TABLE_ENVS)
            for offset, ln in enumerate(prose_url_lines):
                if not ln.strip():
                    continue
                if re.match(r"^\s*\\(?:newcommand|renewcommand|def|Declare|hypersetup|SetHeader|Dualverse)\b", ln):
                    continue
                ln_no_fn = FOOTNOTE_RE.sub("", ln)
                m_url = INLINE_BARE_URL_RE.search(ln_no_fn)
                if not m_url:
                    continue
                before = ln_no_fn[: m_url.start()]
                after = ln_no_fn[m_url.end() :]
                before_cjk = len(CJK_RE.findall(before))
                after_cjk = len(CJK_RE.findall(after))
                # Skip dedicated metadata lines such as "代码：\url{...}\\" with no trailing prose
                is_meta_line = after_cjk == 0 and bool(re.search(r"[：:]\s*\}?\s*$", before.strip()))
                if not is_meta_line and (before_cjk + after_cjk >= 4) and (after_cjk > 0 or before_cjk >= 6):
                    inline_bare_urls.append({
                        "file": rel,
                        "line": start_line + offset,
                        "snippet": m_url.group(0)[:140],
                    })

    # 00README.json consistency check
    readme_issues: list[str] = []
    readme_path = project_dir / "00README.json"
    if readme_path.is_file():
        try:
            meta = json.loads(readme_path.read_text(encoding="utf-8", errors="replace"))
            compiler = (meta.get("process") or {}).get("compiler")
            if uses_unicode_engine and compiler == "pdflatex":
                readme_issues.append("00README.json process.compiler is still 'pdflatex' while project loads Unicode CJK packages.")
            if bbl_files and not has_bib:
                ignored = {
                    str(s.get("filename") or "").replace("\\", "/")
                    for s in (meta.get("sources") or [])
                    if isinstance(s, dict) and str(s.get("usage") or "").lower() == "ignore"
                }
                for bbl in bbl_files:
                    if bbl in ignored:
                        readme_issues.append(f"00README.json marks prebuilt '{bbl}' as 'ignore' although no .bib file exists.")
        except json.JSONDecodeError as exc:
            readme_issues.append(f"00README.json is not valid JSON: {exc}")

    # Only warn on \emph with CJK when \emph was not redefined
    emph_warnings = [] if emph_redefined else cjk_emph_hits

    has_fail = bool(
        cjk_italic_hits
        or placeholder_hits
        or hardcoded_paths
        or readme_issues
        or (strict_english and english_prose_hits)
    )
    has_warn = bool(emph_warnings or (english_prose_hits and not strict_english) or inline_bare_urls)
    status = "fail" if has_fail else ("warn" if has_warn else "pass")
    return {
        "status": status,
        "uses_unicode_engine": uses_unicode_engine,
        "cjk_mechanical_italics": cjk_italic_hits[:30],
        "cjk_emph_warnings": emph_warnings[:30],
        "placeholders": placeholder_hits[:30],
        "hardcoded_paths": hardcoded_paths[:30],
        "readme_issues": readme_issues,
        "inline_bare_urls": inline_bare_urls[:30],
        "residual_english_candidates": english_prose_hits[:30],
        "residual_english_count": len(english_prose_hits),
    }


def check_log_audit(log_path: Path | None, overfull_pt: float) -> dict:
    if log_path is None or not log_path.is_file():
        return {"status": "not_run", "reason": "No TeX .log file found."}

    raw = log_path.read_text(encoding="utf-8", errors="replace")
    lines = raw.splitlines()

    errors: list[str] = []
    missing_chars: list[str] = []
    undefined_refs: list[str] = []
    font_warnings: list[str] = []
    overfull_boxes: list[str] = []
    underfull_10000: list[str] = []

    for ln in lines:
        s = ln.strip()
        if s.startswith("! "):
            errors.append(s[:160])
        elif "Missing character: There is no " in s:
            missing_chars.append(s[:160])
        elif (
            "LaTeX Warning: Reference " in s
            or "LaTeX Warning: Citation " in s
            or "There were undefined references" in s
            or "There were undefined citations" in s
            or "Rerun to get cross-references right" in s
        ):
            undefined_refs.append(s[:160])
        elif "LaTeX Font Warning: Font shape " in s or "Some font shapes were not available" in s:
            font_warnings.append(s[:160])
        elif s.startswith("Overfull \\hbox"):
            m = re.search(r"\(([0-9.]+)pt too wide\)", s)
            pts = float(m.group(1)) if m else overfull_pt + 1.0
            if pts > overfull_pt:
                overfull_boxes.append(s[:160])
        elif s.startswith("Overfull \\vbox"):
            m = re.search(r"\(([0-9.]+)pt too high\)", s)
            pts = float(m.group(1)) if m else overfull_pt + 1.0
            if pts > overfull_pt:
                overfull_boxes.append(s[:160])
        elif "Underfull \\hbox (badness 10000)" in s:
            underfull_10000.append(s[:160])

    has_fail = bool(errors or missing_chars or undefined_refs or overfull_boxes)
    has_warn = bool(font_warnings or underfull_10000)
    status = "fail" if has_fail else ("warn" if has_warn else "pass")
    return {
        "status": status,
        "log_path": str(log_path),
        "error_count": len(errors),
        "errors": errors[:20],
        "missing_char_count": len(missing_chars),
        "missing_chars": missing_chars[:20],
        "undefined_ref_count": len(undefined_refs),
        "undefined_refs": undefined_refs[:20],
        "font_warning_count": len(font_warnings),
        "font_warnings": font_warnings[:20],
        "overfull_count": len(overfull_boxes),
        "overfull_boxes": overfull_boxes[:20],
        "underfull_badness_10000_count": len(underfull_10000),
        "underfull_badness_10000": underfull_10000[:20],
    }


def check_pdf_audit(pdf_path: Path | None, canonical_pdf: Path | None) -> tuple[dict, list[int]]:
    if pdf_path is None or not pdf_path.is_file():
        return {"status": "not_run", "reason": "No compiled PDF file found."}, []

    header = pdf_path.read_bytes()[:8]
    is_pdf = header.startswith(b"%PDF-")
    size, md5_hex, sha256_hex = file_hashes(pdf_path)

    canonical_check: dict = {"status": "not_run"}
    if canonical_pdf is not None:
        if not canonical_pdf.is_file():
            canonical_check = {"status": "fail", "error": f"Canonical PDF missing: {canonical_pdf}"}
        else:
            c_size, c_md5, c_sha = file_hashes(canonical_pdf)
            same = (c_sha == sha256_hex)
            canonical_check = {
                "status": "pass" if same else "fail",
                "path": str(canonical_pdf),
                "bytes": c_size,
                "md5": c_md5,
                "sha256": c_sha,
                "identical": same,
            }

    pdfinfo_res: dict = {"status": "not_run"}
    pdfinfo_bin = shutil.which("pdfinfo")
    pages_total = 0
    if pdfinfo_bin:
        proc = subprocess.run([pdfinfo_bin, str(pdf_path)], capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)
        if proc.returncode == 0:
            kv: dict[str, str] = {}
            for ln in proc.stdout.splitlines():
                if ":" in ln:
                    k, v = ln.split(":", 1)
                    kv[k.strip()] = v.strip()
            pages_total = int(kv["Pages"]) if kv.get("Pages", "").isdigit() else 0
            pdfinfo_res = {
                "status": "pass",
                "pages": pages_total,
                "page_size": kv.get("Page size"),
                "page_rot": kv.get("Page rot"),
                "encrypted": kv.get("Encrypted"),
                "pdf_version": kv.get("PDF version"),
            }
        else:
            pdfinfo_res = {"status": "fail", "error": proc.stderr.strip()[:200]}

    pdffonts_res: dict = {"status": "not_run"}
    pdffonts_bin = shutil.which("pdffonts")
    if pdffonts_bin:
        proc = subprocess.run([pdffonts_bin, str(pdf_path)], capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)
        if proc.returncode == 0:
            fonts: list[dict] = []
            unembedded: list[str] = []
            for ln in proc.stdout.splitlines()[2:]:
                m = re.search(r"\s+(yes|no)\s+(yes|no)\s+(yes|no)\s+\d+\s+\d+\s*$", ln)
                if not m:
                    continue
                prefix = ln[: m.start()].strip()
                fname = prefix.split()[0] if prefix else ""
                emb, sub, uni = m.group(1), m.group(2), m.group(3)
                fonts.append({"name": fname, "emb": emb, "sub": sub, "uni": uni})
                if emb != "yes":
                    unembedded.append(fname)
            pdffonts_res = {
                "status": "fail" if unembedded else "pass",
                "font_count": len(fonts),
                "unembedded_fonts": unembedded,
                "fonts": fonts,
            }
        else:
            pdffonts_res = {"status": "fail", "error": proc.stderr.strip()[:200]}

    pdftotext_res: dict = {"status": "not_run"}
    recommended_pages: set[int] = set()
    pdftotext_bin = shutil.which("pdftotext")
    if pdftotext_bin:
        proc = subprocess.run([pdftotext_bin, str(pdf_path), "-"], capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)
        if proc.returncode == 0:
            norm_txt = proc.stdout.replace("\r\n", "\n")
            total_chars = len(norm_txt)
            cjk_chars = len(CJK_RE.findall(norm_txt))
            ufffd_count = norm_txt.count("\ufffd")
            raw_pages = norm_txt.split("\x0c")
            if raw_pages and not raw_pages[-1].strip():
                raw_pages = raw_pages[:-1]
            if not pages_total:
                pages_total = len(raw_pages)
            if pages_total >= 1:
                recommended_pages.add(1)
                recommended_pages.add(pages_total)
            appendix_added = False
            for idx, pg in enumerate(raw_pages, 1):
                if re.search(r"(?m)^\s*(?:图|表|Figure|Table|Fig\.)\s*[0-9A-Za-z]", pg):
                    recommended_pages.add(idx)
                if not appendix_added and re.search(r"(?m)^\s*(?:附录|Appendix)\s*[A-Z0-9]", pg):
                    recommended_pages.add(idx)
                    appendix_added = True
            text_failed = (ufffd_count > 0) or (cjk_chars == 0)
            pdftotext_res = {
                "status": "fail" if text_failed else "pass",
                "total_chars_lf": total_chars,
                "cjk_chars": cjk_chars,
                "ufffd_count": ufffd_count,
            }
        else:
            pdftotext_res = {"status": "fail", "error": proc.stderr.strip()[:200]}
    elif pages_total >= 1:
        recommended_pages.add(1)
        recommended_pages.add(pages_total)

    sub_statuses = [
        canonical_check["status"],
        pdfinfo_res["status"],
        pdffonts_res["status"],
        pdftotext_res["status"],
    ]
    overall = "fail" if (not is_pdf or "fail" in sub_statuses) else "pass"
    return {
        "status": overall,
        "path": str(pdf_path),
        "valid_pdf_header": is_pdf,
        "bytes": size,
        "md5": md5_hex,
        "sha256": sha256_hex,
        "canonical_pdf": canonical_check,
        "pdfinfo": pdfinfo_res,
        "pdffonts": pdffonts_res,
        "pdftotext": pdftotext_res,
    }, sorted(recommended_pages)


def run(args: argparse.Namespace) -> tuple[dict, int]:
    project_dir = Path(args.project_dir).expanduser().resolve()
    if not project_dir.is_dir():
        return {"ok": False, "passed": False, "error": f"Project directory not found: {project_dir}"}, 1

    orig_dir: Path | None = None
    if args.orig_dir:
        orig_dir = Path(args.orig_dir).expanduser().resolve()
    elif (project_dir / "arxiv_original" / "src").is_dir():
        orig_dir = project_dir / "arxiv_original" / "src"

    entrypoint = resolve_entrypoint(project_dir, args.entrypoint)
    stem = Path(entrypoint).stem if entrypoint else "main"

    log_path = Path(args.log).expanduser().resolve() if args.log else (project_dir / f"{stem}.log")
    if not args.log and not log_path.is_file():
        log_path = None

    pdf_path = Path(args.pdf).expanduser().resolve() if args.pdf else (project_dir / f"{stem}.pdf")
    if not args.pdf and not pdf_path.is_file():
        pdf_path = None

    canonical_pdf = Path(args.canonical_pdf).expanduser().resolve() if args.canonical_pdf else None

    orig_res = check_original_copy(project_dir, orig_dir)
    struct_res = check_structure_parity(project_dir, orig_dir)
    hygiene_res = check_tex_hygiene(project_dir, strict_english=args.strict_english)
    log_res = check_log_audit(log_path, args.overfull_pt)
    pdf_res, recommended_pages = check_pdf_audit(pdf_path, canonical_pdf)

    checks = {
        "original_copy": orig_res,
        "structure_parity": struct_res,
        "tex_hygiene": hygiene_res,
        "log_audit": log_res,
        "pdf_audit": pdf_res,
    }

    defects: list[str] = []
    warnings: list[str] = []
    for name, res in checks.items():
        st = res.get("status")
        if st == "fail":
            defects.append(name)
        elif st == "warn":
            warnings.append(name)

    passed = len(defects) == 0
    report = {
        "ok": True,
        "passed": passed,
        "project_dir": str(project_dir),
        "orig_dir": str(orig_dir) if orig_dir else None,
        "entrypoint": entrypoint,
        "defects": defects,
        "warnings": warnings,
        "checks": checks,
        "recommended_visual_pages": recommended_pages,
    }
    return report, (0 if passed else 1)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--project-dir", required=True, help="Translated TeX project root directory.")
    p.add_argument("--orig-dir", help="Untouched source TeX directory (default: <project-dir>/arxiv_original/src if present).")
    p.add_argument("--entrypoint", help="Entrypoint .tex relative path (auto-detected if omitted).")
    p.add_argument("--pdf", help="Compiled PDF path (default: <project-dir>/<entrypoint_stem>.pdf if present).")
    p.add_argument("--canonical-pdf", help="Optional deliverable copy PDF path to verify SHA-256 identity.")
    p.add_argument("--log", help="TeX .log path (default: <project-dir>/<entrypoint_stem>.log if present).")
    p.add_argument("--overfull-pt", type=float, default=1.0, help="Overfull box failure threshold in pt (default: 1.0).")
    p.add_argument("--strict-english", action="store_true", help="Treat residual English prose candidates as failures.")
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    report, code = run(args)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
