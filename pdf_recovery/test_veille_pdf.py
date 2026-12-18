import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import veille_pdf as v


TITLE = "A Test of Scientific Hardware Security and Trust Chains"


def pdf(title):
    # Minimal valid PDF with embedded text, no external test dependency.
    message = title + " " + "Scientific research and verification of secure embedded systems. " * 4
    content = ("BT /F1 12 Tf 25 700 Td (" + message + ") Tj ET").encode()
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Length " + str(len(content)).encode() + b" >>\nstream\n" + content + b"\nendstream",
    ]
    data = b"%PDF-1.4\n"
    offsets = []
    for i, obj in enumerate(objects, 1):
        offsets.append(len(data))
        data += str(i).encode() + b" 0 obj\n" + obj + b"\nendobj\n"
    xref = len(data)
    data += b"xref\n0 6\n0000000000 65535 f \n"
    data += b"".join(f"{o:010d} 00000 n \n".encode() for o in offsets)
    return data + f"trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()


class TestPipeline(unittest.TestCase):
    def setUp(self):
        self.paper = v.Paper(TITLE, "10.1000/example", date="2025", themes=["RoT"])
        self.pdf = pdf(TITLE)

    def test_normalize_doi(self):
        self.assertEqual(v.norm_doi("https://doi.org/10.1000/EXAMPLE"), self.paper.doi)
        self.assertEqual(v.norm_doi("https://example.com/a"), "")

    def test_merge_and_distinct_doi(self):
        other = v.Paper(TITLE, self.paper.doi, themes=["TEE"])
        unrelated = v.Paper(TITLE, "10.1000/other", date="2025")
        papers = v.dedup_papers([other, self.paper, unrelated])
        self.assertEqual(len(papers), 2)
        self.assertEqual(next(p.themes for p in papers if p.doi == self.paper.doi), ["RoT", "TEE"])

    def test_exact_matching_and_conflict(self):
        item = {"key": "ABCD1234", "data": {"title": TITLE, "DOI": self.paper.doi, "date": "2025"}}
        self.assertEqual(v.exact_item(self.paper, [item]), item)
        with self.assertRaises(v.Ambiguous):
            v.exact_item(self.paper, [item, item])

    def test_pdf_validation(self):
        self.assertTrue(v.validate_pdf(self.pdf, self.paper)[0])
        self.assertFalse(v.validate_pdf(pdf("An Unrelated Study of Other Scientific Material"), self.paper)[0])
        self.assertFalse(v.validate_pdf(b"<html>not PDF</html>", self.paper)[0])

    def test_direct_repository(self):
        p = v.Paper(TITLE, url="https://arxiv.org/abs/2502.12345")
        self.assertIn(("https://arxiv.org/pdf/2502.12345", "arXiv"), v.direct_candidates(p))

    def test_checkpoint_and_report(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            state = v.State(root)
            state.register(self.paper)
            state.set(self.paper.pid, status="missing", detail="Not found")
            with self.assertRaises(v.PipelineError):
                v.State(root)
            state.db.close()
            state.lock.close()
            state = v.State(root)
            self.assertEqual(state.get(self.paper.pid)["status"], "missing")
            self.assertIn(TITLE, state.report([self.paper])["PDF_introuvables.csv"].decode("utf-8-sig"))
            state.db.close()
            state.lock.close()

    def run_process(self, quota=False, existing=False):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            state = v.State(root)
            state.register(self.paper)
            resolver = Mock()
            resolver.crossref.return_value = {}
            resolver.find.return_value = self.pdf, "Unpaywall", "ok"
            zotero = Mock()
            zotero.items = []
            zotero.attachments.return_value = []
            zotero.parent.return_value = {"key": "ABCD1234"}
            zotero.attach.return_value = "ATTACH01"
            drive = Mock()
            file = {"id": "test-drive", "md5Checksum": v.md5(self.pdf)}
            drive.match.return_value = file if existing else None
            drive.download.return_value = self.pdf
            drive.pdf.return_value = file
            if quota:
                zotero.attach.side_effect = v.ApiError("Zotero", 413)
            v.process(self.paper, state, resolver, zotero, drive, root)
            row = state.get(self.paper.pid)
            self.assertEqual(row["drive_id"], file["id"])
            self.assertEqual(row["status"], "zotero_pending" if quota else "done")
            if quota:
                self.assertTrue(zotero.storage_blocked)
            if existing:
                resolver.find.assert_not_called()
                drive.pdf.assert_not_called()
            else:
                drive.pdf.assert_called_once()
            state.db.close()
            state.lock.close()

    def test_two_destinations(self):
        self.run_process()

    def test_zotero_quota(self):
        self.run_process(quota=True)

    def test_resume_from_drive(self):
        self.run_process(existing=True)

    def test_pending_attachment(self):
        a = {"data": {"linkMode": "imported_file", "filename": self.paper.filename,
                      "tags": [{"tag": v.AUTO_TAG}], "md5": None}}
        self.assertTrue(v.ZoteroClient.owned_pending(a, self.paper.filename))
        a["data"]["md5"] = "already uploaded"
        self.assertFalse(v.ZoteroClient.owned_pending(a, self.paper.filename))


if __name__ == "__main__":
    unittest.main()
