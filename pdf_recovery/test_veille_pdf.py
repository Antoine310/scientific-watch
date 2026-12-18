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
        # Some CI sandboxes place temporary directories inside the real checkout.
        # Simulate another checkout path so local-drive tests exercise the sync folder.
        self.actual_module = v.__file__
        fake_checkout = Path(v.__file__).parent / "test-checkout" / "pdf_recovery" / "veille_pdf.py"
        patcher = patch.object(v, "__file__", str(fake_checkout))
        patcher.start()
        self.addCleanup(patcher.stop)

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

    def test_http_repository_upgraded(self):
        p = v.Paper(TITLE, url="http://arxiv.org/abs/2502.12345v1")
        self.assertIn(("https://arxiv.org/pdf/2502.12345v1", "arXiv"), v.direct_candidates(p))
        self.assertEqual(v.https_url("http://example.org/a.pdf#page=1"), "https://example.org/a.pdf")
        self.assertEqual(v.https_url("http://name:secret@example.org/article"), "")
        self.assertEqual(v.https_url("file:///etc/passwd"), "")

    def test_usenix_public_link(self):
        p = v.Paper(TITLE, url="https://www.usenix.org/conference/osdi21/presentation/author")
        self.assertIn(("https://www.usenix.org/system/files/osdi21-author.pdf", "USENIX"), v.direct_candidates(p))

    def test_public_page_parser(self):
        html = """
        <meta name="citation_pdf_url" content="http://example.org/article.pdf">
        <a href="/paper.pdf">PDF</a>
        <a href="/slides.pdf">Download slides</a>
        <a href="/bitstreams/12345678-1234-1234-1234-123456789012/download">Download</a>
        <a href="javascript:alert(1)">Download PDF</a>
        """
        links = v.landing_pdf_links(html, "https://example.org/landing")
        self.assertEqual(links, [
            "https://example.org/article.pdf",
            "https://example.org/paper.pdf",
            "https://example.org/bitstreams/12345678-1234-1234-1234-123456789012/download",
        ])

    def test_dspace_handle_fallback(self):
        p = v.Paper(TITLE, url="http://hdl.handle.net/1721.1/12345")
        resolver = v.Resolver("test@example.org", "")
        _, landings, _ = resolver.candidates(p, {})
        self.assertIn(("https://dspace.mit.edu/handle/1721.1/12345", "MIT DSpace"), landings)

    def test_landing_fallback(self):
        p = v.Paper(TITLE, url="https://example.org/article")
        resolver = v.Resolver("test@example.org", "")
        with patch.object(resolver, "pause"), patch.object(v, "read_landing", return_value=(None, ["https://example.org/pdf"])), patch.object(v, "download_public", return_value=self.pdf) as fetch:
            data, source, _ = resolver.find(p, {})
        self.assertEqual(data, self.pdf)
        self.assertEqual(source, "page Notion")
        self.assertEqual(fetch.call_args.args[0], "https://example.org/pdf")

    def test_title_acronym_validation(self):
        formal = v.Paper("An Open Framework for Trusted Execution Environments")
        self.assertTrue(v.validate_pdf(pdf("An Open Framework for TEEs"), formal)[0])
        self.assertFalse(v.validate_pdf(pdf("Different Framework for Other TEEs"), formal)[0])
        self.assertFalse(v.same_title("An Open Framework for TEEs", formal.title))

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
            v.process(self.paper, state, resolver, zotero, drive, root, upload_zotero_pdfs=True)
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

    def test_local_drive_copy_reopen_and_no_overwrite(self):
        with tempfile.TemporaryDirectory() as d:
            base = Path(d)
            drive = v.DriveClient(base, "Veille scientifique — PDF")
            self.assertIsNone(drive.match(self.paper))
            result = drive.pdf(self.paper, self.pdf)
            self.assertEqual(result["id"], "PDF/" + self.paper.filename)
            self.assertEqual(drive.download(result), self.pdf)
            self.assertEqual(drive.pdf(self.paper, self.pdf), result)
            reopened = v.DriveClient(base, "Veille scientifique — PDF")
            self.assertEqual(reopened.match(self.paper), result)
            with self.assertRaises(v.Ambiguous):
                reopened.pdf(self.paper, pdf(TITLE + " Version Two"))
            self.assertEqual(len(list(reopened.pdf_folder.glob("*.pdf"))), 1)
            self.assertEqual(reopened.download(result), self.pdf)

    def test_local_drive_reuse_when_doi_added(self):
        with tempfile.TemporaryDirectory() as d:
            drive = v.DriveClient(Path(d), "Veille")
            no_doi = v.Paper(TITLE, date="2025")
            result = drive.pdf(no_doi, self.pdf)
            reopened = v.DriveClient(Path(d), "Veille")
            self.assertEqual(reopened.match(self.paper), result)

    def test_local_drive_conflicting_doi(self):
        with tempfile.TemporaryDirectory() as d:
            drive = v.DriveClient(Path(d), "Veille")
            drive.pdf(self.paper, self.pdf)
            other = v.Paper(TITLE, "10.1000/different", date="2025")
            with self.assertRaises(v.Ambiguous):
                drive.match(other)

    def test_local_drive_repo_rejected(self):
        with patch.object(v, "__file__", self.actual_module):
            with self.assertRaises(v.LocalDriveError):
                v.DriveClient(Path(self.actual_module).parent, "not-a-drive")

    def test_local_drive_missing_folder(self):
        with tempfile.TemporaryDirectory() as d:
            missing = Path(d) / "absent"
            with self.assertRaises(v.LocalDriveError):
                v.DriveClient(missing, "Veille")
            self.assertFalse(missing.exists())

    def test_local_drive_reports(self):
        with tempfile.TemporaryDirectory() as d:
            drive = v.DriveClient(Path(d), "Veille")
            drive.reports({"progression.csv": b"header", "PDF_introuvables.csv": b"missing"})
            self.assertEqual((drive.root / "progression.csv").read_bytes(), b"header")
            self.assertEqual((drive.manual_folder / "PDF_introuvables.csv").read_bytes(), b"missing")
            drive.reports({"progression.csv": b"new report"})
            self.assertEqual((drive.root / "progression.csv").read_bytes(), b"new report")

    def test_local_drive_process_and_resume(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            drive = v.DriveClient(root, "Veille")
            state_dir = root / "state"
            state = v.State(state_dir)
            state.register(self.paper)
            resolver = Mock()
            resolver.crossref.return_value = {}
            resolver.find.return_value = self.pdf, "Unpaywall", "ok"
            zotero = Mock()
            zotero.items = []
            zotero.attachments.return_value = []
            zotero.parent.return_value = {"key": "ABCD1234"}
            zotero.attach.side_effect = v.ApiError("Zotero", 413)
            v.process(self.paper, state, resolver, zotero, drive, root, upload_zotero_pdfs=True)
            self.assertEqual(state.get(self.paper.pid)["status"], "zotero_pending")
            self.assertTrue((drive.pdf_folder / self.paper.filename).is_file())
            zotero.attach.side_effect = None
            zotero.attach.return_value = "ATTACH01"
            resolver.find.reset_mock()
            reopened = v.DriveClient(root, "Veille")
            v.process(self.paper, state, resolver, zotero, reopened, root, upload_zotero_pdfs=True)
            resolver.find.assert_not_called()
            self.assertEqual(state.get(self.paper.pid)["status"], "done")
            self.assertIn("PDF/" + self.paper.filename, state.report([self.paper])["progression.csv"].decode("utf-8-sig"))
            state.db.close()
            state.lock.close()

    def test_metadata_only_then_upgrade(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            drive = v.DriveClient(root, "Veille")
            state = v.State(root / "state")
            state.register(self.paper)
            resolver = Mock()
            resolver.crossref.return_value = {}
            resolver.find.return_value = self.pdf, "Unpaywall", "ok"
            zotero = Mock()
            zotero.items = []
            zotero.attachments.return_value = []
            zotero.parent.return_value = {"key": "ABCD1234"}
            zotero.attach.return_value = "ATTACH01"

            # Default: archive and create bibliographic metadata, not an attachment.
            v.process(self.paper, state, resolver, zotero, drive, root)
            row = state.get(self.paper.pid)
            self.assertEqual(row["status"], "metadata_done")
            self.assertEqual(row["zotero_item"], "ABCD1234")
            self.assertEqual(row["zotero_attachment"], "")
            zotero.attach.assert_not_called()
            self.assertTrue((drive.pdf_folder / self.paper.filename).is_file())
            reports = state.report([self.paper])
            mapping = reports["Correspondance_Zotero_Drive.csv"].decode("utf-8-sig")
            self.assertIn("ABCD1234", mapping)
            self.assertIn("PDF/" + self.paper.filename, mapping)
            self.assertIn("metadata_done", reports["Zotero_a_completer.csv"].decode("utf-8-sig"))
            drive.reports(reports)
            self.assertTrue((drive.root / "Correspondance_Zotero_Drive.csv").is_file())
            # If storage is upgraded later, use the existing PDF without re-downloading.
            resolver.find.reset_mock()
            reopened = v.DriveClient(root, "Veille")
            v.process(self.paper, state, resolver, zotero, reopened, root, upload_zotero_pdfs=True)
            self.assertEqual(state.get(self.paper.pid)["status"], "done")
            resolver.find.assert_not_called()
            zotero.attach.assert_called_once()
            state.db.close()
            state.lock.close()

    def test_pending_attachment(self):
        a = {"data": {"linkMode": "imported_file", "filename": self.paper.filename,
                      "tags": [{"tag": v.AUTO_TAG}], "md5": None}}
        self.assertTrue(v.ZoteroClient.owned_pending(a, self.paper.filename))
        a["data"]["md5"] = "already uploaded"
        self.assertFalse(v.ZoteroClient.owned_pending(a, self.paper.filename))


if __name__ == "__main__":
    unittest.main()
