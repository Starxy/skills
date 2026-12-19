#!/usr/bin/env python3
"""Offline unit tests for fetch_arxiv_source.py and preflight_audit.py."""

from __future__ import annotations

import io
import json
import sys
import tarfile
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest.mock import patch

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import fetch_arxiv_source as fas
import preflight_audit as pa


def make_tar_gz(entries: list[tuple[str, bytes | str]], link_entries: list[tuple[str, str, int]] | None = None) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, data in entries:
            raw = data.encode("utf-8") if isinstance(data, str) else data
            info = tarfile.TarInfo(name=name)
            info.size = len(raw)
            tf.addfile(info, io.BytesIO(raw))
        for name, target, kind in (link_entries or []):
            info = tarfile.TarInfo(name=name)
            info.type = kind
            info.linkname = target
            tf.addfile(info)
    return buf.getvalue()


def make_synthetic_pdf_with_stream(text: str) -> bytes:
    compressed = zlib.compress(text.encode("latin-1"))
    return b"%PDF-1.4\n1 0 obj\n<< /Length " + str(len(compressed)).encode() + b" /Filter /FlateDecode >>\nstream\n" + compressed + b"\nendstream\nendobj\n%%EOF\n"


class FakeHTTPResponse:
    def __init__(self, payload: bytes, status: int = 200):
        self._payload = payload
        self.status = status

    def read(self) -> bytes:
        return self._payload

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class FetchArxivSourceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def run_cli(self, argv: list[str]) -> tuple[dict, int]:
        args = fas.build_parser().parse_args(argv)
        return fas.run(args)

    def test_detect_modern_doi_url_legacy_and_pdf_stamp(self):
        res, code = self.run_cli(["--doi", "10.48550/arXiv.2610.08927", "--detect-only"])
        self.assertEqual(code, 0)
        self.assertEqual(res["resolved_id"], "2610.08927")
        self.assertIsNone(res["locked_version"])

        res, code = self.run_cli(["--url", "https://arxiv.org/abs/2405.17631v3", "--detect-only"])
        self.assertEqual(code, 0)
        self.assertEqual(res["resolved_id"], "2405.17631v3")
        self.assertEqual(res["locked_version"], "v3")

        res, code = self.run_cli(["--arxiv", "cs/0112017v1", "--detect-only"])
        self.assertEqual(code, 0)
        self.assertEqual(res["resolved_id"], "cs/0112017v1")

        pdf_file = self.root / "sample.pdf"
        pdf_file.write_bytes(make_synthetic_pdf_with_stream("arXiv:2610.08927v1 [cs.AI] 6 Oct 2026"))
        with patch("fetch_arxiv_source.shutil.which", return_value=None):
            res, code = self.run_cli(["--doi", "10.48550/arXiv.2610.08927", "--pdf", str(pdf_file), "--detect-only"])
        self.assertEqual(code, 0)
        self.assertEqual(res["resolved_id"], "2610.08927v1")
        self.assertEqual(res["locked_version"], "v1")
        self.assertEqual(res["eprint_url"], "https://arxiv.org/e-print/2610.08927v1")

    def test_version_conflict_is_rejected(self):
        pdf_file = self.root / "v3.pdf"
        pdf_file.write_bytes(make_synthetic_pdf_with_stream("arXiv:2405.17631v3 [q-bio.GN]"))
        with patch("fetch_arxiv_source.shutil.which", return_value=None):
            res, code = self.run_cli(["--url", "https://arxiv.org/abs/2405.17631v2", "--pdf", str(pdf_file), "--detect-only"])
        self.assertEqual(code, 1)
        self.assertFalse(res["ok"])
        self.assertEqual(res["status"], "version_conflict")

    def test_non_arxiv_input_returns_not_arxiv(self):
        pdf_file = self.root / "journal.pdf"
        pdf_file.write_bytes(make_synthetic_pdf_with_stream("Nature Communications 2025"))
        with patch("fetch_arxiv_source.shutil.which", return_value=None):
            res, code = self.run_cli(["--doi", "10.1038/s41467-025-00001-x", "--pdf", str(pdf_file), "--detect-only"])
        self.assertEqual(code, 0)
        self.assertEqual(res["status"], "not_arxiv")
        self.assertFalse(res["tex_available"])

    def test_unsafe_tar_archives_are_rejected_before_extraction(self):
        cases = [
            ("traversal", make_tar_gz([("../escape.tex", "bad")]), None),
            ("absolute", make_tar_gz([("/etc/passwd", "bad")]), None),
            ("symlink", make_tar_gz([("main.tex", "ok")], [("link.tex", "/etc/hosts", tarfile.SYMTYPE)]), None),
        ]
        for label, payload, _ in cases:
            with self.subTest(case=label):
                out_dir = self.root / f"unsafe_{label}"
                with patch("urllib.request.urlopen", return_value=FakeHTTPResponse(payload)):
                    res, code = self.run_cli(["--arxiv", "2610.08927v1", "--out-dir", str(out_dir)])
                self.assertEqual(code, 1)
                self.assertEqual(res["status"], "unsafe_archive")
                self.assertFalse((out_dir / "main.tex").exists())

    def test_valid_tarball_extraction_and_prebuilt_bbl_detection(self):
        readme = json.dumps({
            "spec_version": 1,
            "process": {"compiler": "pdflatex"},
            "sources": [
                {"filename": "main.tex", "usage": "toplevel"},
                {"filename": "main.bbl", "usage": "ignore"},
            ],
        })
        payload = make_tar_gz([
            ("00README.json", readme),
            ("main.tex", "\\documentclass{article}\n\\usepackage[utf8]{inputenc}\n\\usepackage{helvet}\n\\begin{document}\n\\input{sections/method}\n\\bibliography{refs}\n\\end{document}\n"),
            ("sections/method.tex", "\\section{Method}\\label{sec:m}\nHello \\cite{a2025}.\n"),
            ("main.bbl", "\\begin{thebibliography}{1}\n\\bibitem{a2025} A.\n\\end{thebibliography}\n"),
        ])
        out_dir = self.root / "valid_proj"
        with patch("urllib.request.urlopen", return_value=FakeHTTPResponse(payload)):
            res, code = self.run_cli(["--arxiv", "2610.08927v1", "--out-dir", str(out_dir)])
        self.assertEqual(code, 0)
        self.assertTrue(res["ok"])
        self.assertEqual(res["status"], "extracted")
        self.assertTrue(res["tex_available"])
        self.assertEqual(res["entrypoints"], ["main.tex"])
        self.assertTrue(res["bibliography"]["prebuilt_bbl_only"])
        self.assertTrue(res["bibliography"]["readme_ignores_bbl"])
        self.assertIn("inputenc", res["legacy_tex_packages"])
        self.assertIn("helvet", res["legacy_tex_packages"])
        self.assertTrue((out_dir / "arxiv_original" / "manifest.json").is_file())
        self.assertTrue((out_dir / "arxiv_original" / "src" / "main.tex").is_file())
        self.assertTrue((out_dir / "sections" / "method.tex").is_file())

    def test_pdf_only_submission_returns_graceful_fallback(self):
        out_dir = self.root / "pdf_only_proj"
        with patch("urllib.request.urlopen", return_value=FakeHTTPResponse(b"%PDF-1.5\nfake pdf body")):
            res, code = self.run_cli(["--arxiv", "2610.08927v1", "--out-dir", str(out_dir)])
        self.assertEqual(code, 0)
        self.assertTrue(res["ok"])
        self.assertEqual(res["status"], "pdf_only")
        self.assertFalse(res["tex_available"])


class PreflightAuditTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def make_clean_project(self) -> Path:
        proj = self.root / "clean_proj"
        orig_src = proj / "arxiv_original" / "src"
        orig_src.mkdir(parents=True)

        orig_tex = (
            "\\documentclass{article}\n"
            "\\begin{document}\n"
            "\\section{Method}\\label{sec:method}\n"
            "We test the estimator \\cite{alpha2025}.\n"
            "\\end{document}\n"
        )
        orig_bbl = "\\begin{thebibliography}{1}\n\\bibitem{alpha2025} Alpha 2025.\n\\end{thebibliography}\n"
        (orig_src / "main.tex").write_text(orig_tex, encoding="utf-8")
        (orig_src / "main.bbl").write_text(orig_bbl, encoding="utf-8")

        manifest_files = []
        for fn in ("main.tex", "main.bbl"):
            p = orig_src / fn
            sz, _, sha = pa.file_hashes(p)
            manifest_files.append({"path": fn, "bytes": sz, "sha256": sha})
        (proj / "arxiv_original" / "manifest.json").write_text(
            json.dumps({"files": manifest_files}, indent=2), encoding="utf-8"
        )

        work_tex = (
            "\\documentclass{article}\n"
            "\\usepackage{xeCJK}\n"
            "\\begin{document}\n"
            "\\section{方法}\\label{sec:method}\n"
            "我们测试了该估计器 \\cite{alpha2025}，联系 \\href{mailto:\\EmailMacro}{info@example.org}。\n"
            "\\end{document}\n"
        )
        (proj / "main.tex").write_text(work_tex, encoding="utf-8")
        (proj / "main.bbl").write_text(orig_bbl, encoding="utf-8")
        (proj / "00README.json").write_text(
            json.dumps({
                "spec_version": 1,
                "process": {"compiler": "xelatex"},
                "sources": [{"filename": "main.tex", "usage": "toplevel"}],
            }),
            encoding="utf-8",
        )
        (proj / "main.log").write_text("This is XeTeX, Version 3.141592653\nOutput written on main.pdf (1 page).\n", encoding="utf-8")
        return proj

    def run_audit(self, proj: Path, extra: list[str] | None = None) -> tuple[dict, int]:
        argv = ["--project-dir", str(proj)] + (extra or [])
        args = pa.build_parser().parse_args(argv)
        return pa.run(args)

    def test_clean_project_passes(self):
        proj = self.make_clean_project()
        res, code = self.run_audit(proj)
        self.assertEqual(code, 0)
        self.assertTrue(res["passed"])
        self.assertEqual(res["checks"]["original_copy"]["status"], "pass")
        self.assertEqual(res["checks"]["structure_parity"]["status"], "pass")
        self.assertEqual(res["checks"]["tex_hygiene"]["status"], "pass")
        self.assertEqual(res["checks"]["log_audit"]["status"], "pass")
        self.assertEqual(res["checks"]["pdf_audit"]["status"], "not_run")

    def test_catches_original_copy_mutation(self):
        proj = self.make_clean_project()
        (proj / "arxiv_original" / "src" / "main.tex").write_text("mutated", encoding="utf-8")
        res, code = self.run_audit(proj)
        self.assertEqual(code, 1)
        self.assertEqual(res["checks"]["original_copy"]["status"], "fail")

    def test_catches_dropped_label_and_cite(self):
        proj = self.make_clean_project()
        (proj / "main.tex").write_text(
            "\\documentclass{article}\n\\usepackage{xeCJK}\n\\begin{document}\n\\section{方法}\n无引用正文。\n\\end{document}\n",
            encoding="utf-8",
        )
        res, code = self.run_audit(proj)
        self.assertEqual(code, 1)
        self.assertEqual(res["checks"]["structure_parity"]["missing_labels"], ["sec:method"])
        self.assertEqual(res["checks"]["structure_parity"]["missing_cites"], ["alpha2025"])

    def test_catches_cjk_italic_stale_readme_hardcoded_path_and_log_defects(self):
        proj = self.make_clean_project()
        (proj / "main.tex").write_text(
            "\\documentclass{article}\n\\usepackage{xeCJK}\n"
            "% \\textit{注释中的中文不应报错}\n"
            "\\setCJKmainfont{C:\\Users\\foo\\font.otf}\n"
            "\\begin{document}\n"
            "\\section{方法}\\label{sec:method}\n"
            "这里有\\textit{中文机械斜体}与 \\cite{alpha2025}。\n"
            "\\end{document}\n",
            encoding="utf-8",
        )
        (proj / "00README.json").write_text(
            json.dumps({
                "spec_version": 1,
                "process": {"compiler": "pdflatex"},
                "sources": [
                    {"filename": "main.tex", "usage": "toplevel"},
                    {"filename": "main.bbl", "usage": "ignore"},
                ],
            }),
            encoding="utf-8",
        )
        (proj / "main.log").write_text(
            "Missing character: There is no ☒ (U+2612) in font FandolSong!\n"
            "Overfull \\hbox (14.2pt too wide) in paragraph at lines 10--12\n",
            encoding="utf-8",
        )
        res, code = self.run_audit(proj)
        self.assertEqual(code, 1)
        hyg = res["checks"]["tex_hygiene"]
        self.assertEqual(hyg["status"], "fail")
        self.assertEqual(len(hyg["cjk_mechanical_italics"]), 1)
        self.assertEqual(len(hyg["hardcoded_paths"]), 1)
        self.assertEqual(len(hyg["readme_issues"]), 2)
        log = res["checks"]["log_audit"]
        self.assertEqual(log["status"], "fail")
        self.assertEqual(log["missing_char_count"], 1)
        self.assertEqual(log["overfull_count"], 1)

    def test_inline_bare_url_warns_while_compact_href_passes(self):
        proj = self.make_clean_project()
        (proj / "main.tex").write_text(
            "\\documentclass{article}\n\\usepackage{xeCJK}\n\\begin{document}\n"
            "\\section{方法}\\label{sec:method}\n"
            "我们在 \\href{https://huggingface.co/datasets/x}{huggingface.co/datasets/x} 处发布数据 \\cite{alpha2025}。\n"
            "\\end{document}\n",
            encoding="utf-8",
        )
        res, code = self.run_audit(proj)
        self.assertEqual(code, 0)
        self.assertTrue(res["passed"])
        self.assertEqual(res["checks"]["tex_hygiene"]["status"], "warn")
        self.assertEqual(len(res["checks"]["tex_hygiene"]["inline_bare_urls"]), 1)

        (proj / "main.tex").write_text(
            "\\documentclass{article}\n\\usepackage{xeCJK}\n\\begin{document}\n"
            "\\section{方法}\\label{sec:method}\n"
            "模型代码：\\url{https://github.com/org/repo}\\\\\n"
            "我们在 \\href{https://huggingface.co/datasets/x}{此链接} 处发布数据 \\cite{alpha2025}。\n"
            "\\end{document}\n",
            encoding="utf-8",
        )
        res2, code2 = self.run_audit(proj)
        self.assertEqual(code2, 0)
        self.assertEqual(res2["checks"]["tex_hygiene"]["status"], "pass")
        self.assertEqual(res2["checks"]["tex_hygiene"]["inline_bare_urls"], [])


if __name__ == "__main__":
    unittest.main()
