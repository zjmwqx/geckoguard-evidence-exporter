import csv
import hashlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from export_preswap import evidence_csv, export_files, publish_new


EXAMPLE = Path(__file__).parent / "examples" / "synthetic-preswap.json"
SECOND = EXAMPLE.with_name("synthetic-improved-quote.json")
ALLOW = EXAMPLE.with_name("synthetic-allow-p02-shape.json")
SCRIPT = EXAMPLE.parents[1] / "export_preswap.py"
BUILDER = SCRIPT.parent / "scripts" / "build_release.py"
PYTHON = [sys.executable, "-X", "utf8=0", "-B"]


class ExportTests(unittest.TestCase):
    def setUp(self):
        self.result = json.loads(EXAMPLE.read_text(encoding="utf8"))

    def row(self, value):
        contents = evidence_csv(value)
        self.assertIn("\r\n", contents)
        rows = list(csv.DictReader(io.StringIO(contents, newline="")))
        self.assertEqual(len(rows), 1)
        return rows[0]

    def test_snapshot_with_request_citation(self):
        row = self.row(self.result)
        self.assertEqual(row["record_kind"], "synthetic_example")
        self.assertEqual(row["source_mode"], "SNAPSHOT")
        self.assertEqual(row["request_timestamp_utc"], "2026-01-01T12:00:00.000Z")
        self.assertEqual((row["quoted_amount_out"], row["expected_amount_out"], row["quote_deviation_bps"]),
                         ("199.5", "200", "25"))
        for name in ["realized_slippage_bps", "slippage_tolerance_bps", "liquidity_impact_pct"]:
            self.assertEqual(row[name], "")
            self.assertIn(name, row["missing_fields"].split("|"))
        self.assertEqual(json.loads(row["citation_sources"])["cg_1"]["source"], "CoinGecko API")

    def test_mcp_wrapper_and_negative_numbers_and_zero(self):
        self.result.update(quoteDeviationBps=-10, liquidityImpactPct=0)
        raw = self.result["citations"]["req_1"]["rawExcerpt"]
        raw["inputMint"] = '=HYPERLINK("fake", "test")'
        row = self.row({"structuredContent": self.result})
        self.assertEqual(row["quote_deviation_bps"], "-10")
        self.assertEqual(row["liquidity_impact_pct"], "0")
        self.assertEqual(row["input_mint_or_ticker"], "'" + raw["inputMint"])

    def test_missing_request_and_dangling_citation(self):
        del self.result["citations"]["req_1"]
        row = self.row(self.result)
        self.assertEqual(row["quoted_amount_out"], "")
        self.assertEqual(row["request_timestamp_utc"], "")
        self.assertIn("citation:req_1", row["missing_fields"])

    def test_ambiguous_or_wrong_product_rejected(self):
        self.result["citations"]["req_2"] = self.result["citations"]["req_1"]
        with self.assertRaisesRegex(ValueError, "multiple"):
            evidence_csv(self.result)
        with self.assertRaises(ValueError):
            evidence_csv({"pools": []})

    def test_full_p02_allow_and_all_grounded_fields(self):
        result = json.loads(ALLOW.read_bytes())
        row = self.row(result)
        self.assertEqual(len(row), 16)
        self.assertEqual(result["triggeredRules"], [])
        self.assertEqual(row["verdict"], "ALLOW")
        self.assertEqual(row["liquidity_impact_pct"], "0.18")
        self.assertEqual(row["quote_deviation_bps"], "12")
        request = result["citations"]["req_1"]
        self.assertEqual(row["request_timestamp_utc"], request["fetchedAt"])
        for field, key in [("input_mint_or_ticker", "inputMint"), ("output_mint_or_ticker", "outputMint"),
                           ("quoted_amount_out", "quotedAmountOut"), ("amount_in", "amountIn")]:
            self.assertEqual(row[field], str(request["rawExcerpt"][key]))
        self.assertEqual(row["expected_amount_out"], "10000")
        self.assertEqual(row["missing_fields"].split("|"), ["slippage_tolerance_bps", "realized_slippage_bps"])
        lineage = json.loads(row["field_citation_ids"])
        sources = json.loads(row["citation_sources"])
        self.assertEqual(lineage["quote_request"], ["req_1"])
        csv_names = {"expectedAmountOut": "expected_amount_out", "quoteDeviationBps": "quote_deviation_bps",
                     "liquidityImpactPct": "liquidity_impact_pct"}
        for name, ids in result["grounding"].items():
            self.assertIn(name, result)
            self.assertEqual(lineage[csv_names.get(name, name)], ids)
            for cid in ids:
                citation = result["citations"][cid]
                self.assertEqual(sources[cid], {"source": citation["source"], "fetched_at_utc": citation["fetchedAt"]})
        self.assertEqual(sources["policy_1"]["source"], "GeckoGuard Policy")
        self.assertEqual(sources["rpc_1"]["source"], "Solana RPC")

    def test_saved_live_modes_and_other_citation_namespaces(self):
        del self.result["pilotSynthetic"]
        self.result["verdict"] = "WARN"
        for cid, name in [("issuer_1", "Issuer registry"), ("equity_1", "Yahoo Finance")]:
            self.result["citations"][cid] = dict(self.result["citations"]["cg_1"], id=cid, source=name)
        self.result["grounding"]["rwaIssuerExemption"] = ["issuer_1", "equity_1"]
        for mode in ("LIVE_PRO", "LIVE_PUBLIC"):
            with self.subTest(mode=mode):
                self.result["mode"] = mode
                row = self.row(self.result)
                self.assertEqual((row["record_kind"], row["source_mode"], row["verdict"]), ("team_input", mode, "WARN"))
                self.assertEqual(json.loads(row["field_citation_ids"])["rwaIssuerExemption"], ["issuer_1", "equity_1"])
                self.assertEqual(json.loads(row["citation_sources"])["equity_1"]["source"], "Yahoo Finance")

    def test_release_examples_are_marked_offline_snapshots(self):
        for path in (EXAMPLE, SECOND, ALLOW):
            with self.subTest(path=path):
                payload = json.loads(path.read_bytes())
                result = payload.get("structuredContent", payload)
                self.assertIs(result["pilotSynthetic"], True)
                self.assertEqual(result["mode"], "SNAPSHOT")
                for cid, citation in result["citations"].items():
                    self.assertEqual(citation["id"], cid)
                    self.assertEqual(citation["mode"], "SNAPSHOT")
                    self.assertTrue(citation["endpoint"].startswith(("https://example.invalid/", "geckoguard://")))


class CliTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(dir=SCRIPT.parent)
        self.addCleanup(self.directory.cleanup)
        self.folder = Path(self.directory.name)
        self.output = self.folder / "report.csv"

    def invoke(self, *args):
        return subprocess.run([*PYTHON, str(SCRIPT), *map(str, args)], capture_output=True, text=True)

    def test_original_command_byte_identical(self):
        run = self.invoke(EXAMPLE, self.output)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(self.output.read_bytes(), EXAMPLE.with_suffix(".csv").read_bytes())

    def test_batch_preserves_order_source_bytes_and_synthetic_markers(self):
        bom_source = self.folder / "=test.json"
        bom_source.write_bytes(b"\xef\xbb\xbf" + SECOND.read_bytes())
        run = self.invoke("--batch", bom_source, EXAMPLE, self.output)
        self.assertEqual(run.returncode, 0, run.stderr)
        with self.output.open(encoding="utf-8", newline="") as stream:
            rows = list(csv.DictReader(stream))
        self.assertEqual([row["input_order"] for row in rows], ["1", "2"])
        self.assertEqual([row["source_file"] for row in rows], ["'=test.json", EXAMPLE.name])
        for row, source, expected in zip(rows, (bom_source, EXAMPLE), ("-50", "25")):
            self.assertEqual(row["source_sha256"], hashlib.sha256(source.read_bytes()).hexdigest())
            self.assertEqual(row["record_kind"], "synthetic_example")
            self.assertEqual(row["quote_deviation_bps"], expected)
        copy = self.folder / "another.csv"
        self.assertEqual(self.invoke("--batch", bom_source, EXAMPLE, copy).returncode, 0)
        self.assertEqual(self.output.read_bytes(), copy.read_bytes())

    def test_bad_late_input_and_missing_file_leave_no_partial_csv(self):
        bad = self.folder / "bad.json"
        for content in ("{", "{}", None):
            with self.subTest(content=content):
                if content is None:
                    bad.unlink()
                else:
                    bad.write_text(content, encoding="utf-8")
                run = self.invoke("--batch", EXAMPLE, bad, self.output)
                self.assertNotEqual(run.returncode, 0)
                self.assertIn("input 2", run.stderr)
                self.assertIn(bad.name, run.stderr)
                self.assertFalse(self.output.exists())
                self.assertEqual(list(self.folder.glob(".preswap-*.tmp")), [])

    def test_existing_target_and_competing_writers(self):
        self.output.write_bytes(b"preserve me")
        self.assertNotEqual(self.invoke("--batch", EXAMPLE, SECOND, self.output).returncode, 0)
        self.assertEqual(self.output.read_bytes(), b"preserve me")
        self.output.unlink()
        command = [*PYTHON, str(SCRIPT), "--batch", str(EXAMPLE), str(SECOND), str(self.output)]
        runs = [subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE) for _ in range(2)]
        for run in runs:
            run.communicate(timeout=20)
        self.assertEqual(sorted(run.returncode for run in runs), [0, 1])
        with self.output.open(encoding="utf-8", newline="") as stream:
            self.assertEqual(len(list(csv.DictReader(stream))), 2)
        self.assertEqual(list(self.folder.glob(".preswap-*.tmp")), [])


    def test_version(self):
        run = self.invoke("--version")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(run.stdout, "geckoguard-evidence-exporter 1.0.0\n")
        self.assertEqual(run.stderr, "")

    def test_golden_batch_byte_identical(self):
        run = self.invoke("--batch", EXAMPLE, SECOND, self.output)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(self.output.read_bytes(), EXAMPLE.with_name("synthetic-batch.csv").read_bytes())

    def test_directory_is_top_level_sorted_with_exact_tiebreak(self):
        sources = self.folder / "sources"
        sources.mkdir()
        for name in ("z.JSON", "Stra\u00dfe.json", "STRASSE.json", "Alpha.json"):
            (sources / name).write_bytes(ALLOW.read_bytes())
        (sources / "ignore.txt").write_text("{")
        nested = sources / "subdirectory.json"
        nested.mkdir()
        (nested / "ignored.json").write_text("{")
        summary = self.folder / "manifest.json"
        run = self.invoke("--input-dir", sources, self.output, "--summary", summary)
        self.assertEqual(run.returncode, 0, run.stderr)
        expected = ["Alpha.json", "STRASSE.json", "Stra\u00dfe.json", "z.JSON"]
        manifest = json.loads(summary.read_bytes())["inputs"]
        self.assertEqual([item["source_file"] for item in manifest], expected)
        explicit = self.folder / "explicit.csv"
        run = self.invoke("--batch", *(sources / name for name in expected), explicit)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(self.output.read_bytes(), explicit.read_bytes())

    def test_missing_nondirectory_and_empty_input_directory(self):
        empty = self.folder / "empty"
        empty.mkdir()
        (empty / "note.txt").touch()
        for path, message in [(self.folder / "missing", "does not exist"), (ALLOW, "not a directory"),
                              (empty, "no top-level *.json")]:
            with self.subTest(path=path):
                run = self.invoke("--input-dir", path, self.output)
                self.assertNotEqual(run.returncode, 0)
                self.assertIn(message, run.stderr)
                self.assertFalse(self.output.exists())

    def test_directory_rejects_bad_late_json_and_schema_without_outputs(self):
        (self.folder / "a.json").write_bytes(EXAMPLE.read_bytes())
        bad = self.folder / "z.json"
        summary = self.folder / "audit.md"
        for content in (b"{", b"{}", ALLOW.read_bytes().replace(b'"riskScore": 0', b'"riskScore": NaN')):
            with self.subTest(content=content[:1]):
                bad.write_bytes(content)
                run = self.invoke("--input-dir", self.folder, "--summary", summary, self.output)
                self.assertNotEqual(run.returncode, 0)
                self.assertIn("input 2", run.stderr)
                self.assertIn(bad.name, run.stderr)
                self.assertEqual(sorted(p.name for p in self.folder.iterdir()), ["a.json", "z.json"])

    def test_json_summary_exact_bytes_counts_and_manifest(self):
        summary = self.folder / "summary.json"
        bom_source = self.folder / "=quote.json"
        bom_source.write_bytes(b"\xef\xbb\xbf" + SECOND.read_bytes())
        inputs = [bom_source, EXAMPLE, ALLOW, bom_source]
        run = self.invoke("--batch", *inputs, self.output, "--summary", summary)
        self.assertEqual(run.returncode, 0, run.stderr)
        audit = json.loads(summary.read_bytes())
        self.assertEqual(audit["exporter_version"], "1.0.0")
        self.assertEqual(audit["total_records"], 4)
        self.assertEqual(audit["verdict_counts"], {"ALLOW": 1, "WARN": 0, "BLOCK": 3})
        self.assertEqual(audit["source_modes"], {"SNAPSHOT": 4})
        self.assertEqual(audit["record_kinds"], {"synthetic_example": 4})
        self.assertEqual(audit["quote_deviation_bps"], {"count": 4, "min": -50, "max": 25, "max_abs": 50})
        self.assertEqual(audit["records_with_missing_fields"], 4)
        self.assertEqual(audit["missing_field_counts"], {"liquidity_impact_pct": 3, "realized_slippage_bps": 4,
                                                       "slippage_tolerance_bps": 4})
        self.assertEqual(audit["output_csv_filename"], self.output.name)
        self.assertEqual(audit["output_csv_sha256"], hashlib.sha256(self.output.read_bytes()).hexdigest())
        self.assertEqual(audit["inputs"], [
            {"input_order": index, "source_file": source.name, "source_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
             "verdict": "ALLOW" if source == ALLOW else "BLOCK", "record_kind": "synthetic_example", "source_mode": "SNAPSHOT"}
            for index, source in enumerate(inputs, 1)])
        self.assertEqual(summary.read_bytes(), (json.dumps(audit, sort_keys=True, indent=2) + "\n").encode("utf-8"))
        other = self.folder / "repeat"
        other.mkdir()
        run = self.invoke("--batch", "--summary", other / summary.name, *inputs, other / self.output.name)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual((other / summary.name).read_bytes(), summary.read_bytes())

    def test_summary_with_unknown_and_zero_deviation(self):
        result = json.loads(ALLOW.read_bytes())
        source = self.folder / "source.json"
        summary = self.folder / "audit.json"
        for value in (None, 0):
            with self.subTest(value=value):
                result["quoteDeviationBps"] = value
                source.write_text(json.dumps(result), encoding="utf-8")
                run = self.invoke("--summary", summary, "--batch", source, self.output)
                self.assertEqual(run.returncode, 0, run.stderr)
                audit = json.loads(summary.read_bytes())
                self.assertEqual(audit["quote_deviation_bps"],
                                 {"count": int(value is not None), "min": value, "max": value, "max_abs": value})
                self.assertEqual(audit["missing_field_counts"].get("quote_deviation_bps", 0), int(value is None))
                summary.unlink()
                self.output.unlink()

    def test_markdown_summary_tables_and_hashes(self):
        summary = self.folder / "audit.md"
        run = self.invoke("--summary", summary, "--batch", ALLOW, SECOND, self.output)
        self.assertEqual(run.returncode, 0, run.stderr)
        report = summary.read_bytes().decode("utf-8")
        for snippet in ("| ALLOW | 1 |", "| WARN | 0 |", "| BLOCK | 1 |", "| 2 | -50 | 12 | 50 |",
                        "| slippage_tolerance_bps | 2 |", "| liquidity_impact_pct | 1 |",
                        "| 1 | " + ALLOW.name, "| 2 | " + SECOND.name):
            self.assertIn(snippet, report)
        for path in (self.output, ALLOW, SECOND):
            self.assertIn(hashlib.sha256(path.read_bytes()).hexdigest(), report)
        self.assertNotIn("\r", report)

    def test_existing_destinations_rejected_before_processing(self):
        summary = self.folder / "summary.json"
        for target in (summary, self.output):
            with self.subTest(target=target):
                target.write_bytes(b"owned by someone else")
                run = self.invoke("--batch", self.folder / "missing.json", "--summary", summary, self.output)
                self.assertNotEqual(run.returncode, 0)
                self.assertIn("already exists", run.stderr)
                self.assertEqual(list(self.folder.iterdir()), [target])
                self.assertEqual(target.read_bytes(), b"owned by someone else")
                target.unlink()

    def test_summary_and_csv_must_be_distinct(self):
        subdir = self.folder / "subdir"
        subdir.mkdir()
        alias = subdir / ".." / self.output.name
        run = self.invoke("--batch", ALLOW, self.output, "--summary", alias)
        self.assertNotEqual(run.returncode, 0)
        self.assertIn("same path", run.stderr)
        self.assertEqual(list(self.folder.iterdir()), [subdir])

    def test_failed_summary_staging_leaves_no_csv(self):
        summary = self.folder / "missing" / "summary.md"
        run = self.invoke("--batch", "--summary", summary, ALLOW, self.output)
        self.assertNotEqual(run.returncode, 0)
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_competitor_wins_each_publication_race(self):
        summary = self.folder / "audit.json"
        for taken in (summary, self.output):
            with self.subTest(taken=taken):
                def competing_publish(staged, target):
                    if target == taken:
                        target.write_bytes(b"winner")
                    publish_new(staged, target)

                with patch("export_preswap.publish_new", side_effect=competing_publish), self.assertRaises(FileExistsError):
                    export_files([ALLOW], self.output, True, summary)
                self.assertEqual(list(self.folder.iterdir()), [taken])
                self.assertEqual(taken.read_bytes(), b"winner")
                taken.unlink()

    def test_incompatible_input_options(self):
        summary = self.folder / "audit.json"
        for args in (("--summary", summary, ALLOW), ("--input-dir", ALLOW.parent, EXAMPLE), ("--batch",)):
            with self.subTest(args=args):
                run = self.invoke(*args, self.output)
                self.assertNotEqual(run.returncode, 0)
                self.assertEqual(list(self.folder.iterdir()), [])

    def test_rollback_preserves_replaced_summary(self):
        summary = self.folder / "audit.json"
        replacement = self.folder / "replacement.json"
        replacement.write_bytes(b"another writer's summary")

        def competing_publish(staged, target):
            if target == self.output:
                replacement.replace(summary)
                raise PermissionError("CSV publication failed")
            publish_new(staged, target)

        with patch("export_preswap.publish_new", side_effect=competing_publish), self.assertRaises(PermissionError):
            export_files([ALLOW], self.output, True, summary)
        self.assertEqual(list(self.folder.iterdir()), [summary])
        self.assertEqual(summary.read_bytes(), b"another writer's summary")


@unittest.skipUnless(BUILDER.is_file(), "Building the release requires the source checkout")
class ReleaseTests(unittest.TestCase):
    def test_reproducible_zip_and_extracted_test_suite(self):
        archive_path = SCRIPT.parent / "dist" / "geckoguard-evidence-exporter-v1.0.0.zip"
        digests = []
        for _ in range(2):
            run = subprocess.run([*PYTHON, str(BUILDER)], capture_output=True, text=True, timeout=30)
            self.assertEqual(run.returncode, 0, run.stderr)
            digests.append(hashlib.sha256(archive_path.read_bytes()).hexdigest())
        self.assertEqual(digests[0], digests[1])
        self.assertEqual(list(archive_path.parent.glob("*.tmp")), [])
        expected = ["export_preswap.py", "test_export.py", "README.md", "LICENSE", "COMMERCIAL_CHECKLIST.md",
                    "examples/synthetic-preswap.json", "examples/synthetic-improved-quote.json",
                    "examples/synthetic-allow-p02-shape.json", "examples/synthetic-preswap.csv",
                    "examples/synthetic-batch.csv"]
        with tempfile.TemporaryDirectory(dir=SCRIPT.parent) as directory:
            with ZipFile(archive_path) as archive:
                self.assertEqual(archive.namelist(), expected)
                self.assertIsNone(archive.testzip())
                for entry in archive.infolist():
                    self.assertEqual(entry.date_time, (2026, 12, 3, 0, 0, 0))
                    self.assertEqual(entry.create_system, 3)
                    self.assertEqual(entry.external_attr >> 16, 0o100644)
                    self.assertEqual(archive.read(entry), (SCRIPT.parent / entry.filename).read_bytes())
                archive.extractall(directory)
            run = subprocess.run([*PYTHON, "test_export.py", "-v"], cwd=directory,
                                 capture_output=True, text=True, timeout=180)
            self.assertEqual(run.returncode, 0, run.stderr)
            self.assertIn("test_golden_batch_byte_identical (__main__.CliTests) ... ok", run.stderr)
            self.assertEqual(list(Path(directory).rglob("__pycache__")), [])
            self.assertEqual(list(Path(directory).rglob("*.tmp")), [])


if __name__ == "__main__":
    unittest.main()
