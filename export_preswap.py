"""Export one or more saved GeckoGuard pre-swap results to a new offline evidence CSV."""
import argparse
from collections import Counter
from contextlib import ExitStack
from datetime import datetime, timezone
import hashlib
import html
import json
import math
import os
from pathlib import Path
import re
import sys
import tempfile


VERSION = "1.0.0"
VERDICTS = ("ALLOW", "WARN", "BLOCK")
MODES = ("LIVE_PRO", "LIVE_PUBLIC", "SNAPSHOT")
MANIFEST_FIELDS = ("input_order", "source_file", "source_sha256", "verdict", "record_kind", "source_mode")
NUMERIC_FIELDS = {
    "expected_amount_out": "expectedAmountOut",
    "quote_deviation_bps": "quoteDeviationBps",
    "liquidity_impact_pct": "liquidityImpactPct",
}


def utc_stamp(value):
    if not isinstance(value, str):
        return None
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if stamp.tzinfo is None:
        return None
    return stamp.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def number(value):
    if type(value) in (int, float) and math.isfinite(value):
        return value
    return None


def text(value):
    return value if isinstance(value, str) and value.strip() else None


def evidence_row(payload):
    if not isinstance(payload, dict):
        raise ValueError("Expected a single check-swap result object")
    result = payload.get("structuredContent", payload)
    if not isinstance(result, dict) or result.get("verdict") not in VERDICTS:
        raise ValueError("Expected a P02 check-swap result with a verdict")
    if result.get("mode") not in MODES or "quoteDeviationBps" not in result:
        raise ValueError("Missing P02 mode or quoteDeviationBps")
    citations = result.get("citations")
    grounding = result.get("grounding")
    if not isinstance(citations, dict) or not isinstance(grounding, dict):
        raise ValueError("Expected P02 citation and grounding objects (possibly empty)")
    request_endpoints = ["geckoguard://request/check-swap"]
    if result.get("pilotSynthetic") is True and result["mode"] == "SNAPSHOT":
        request_endpoints.append("https://example.invalid/request/check-swap")
    requests = [(cid, citation) for cid, citation in citations.items()
                if isinstance(citation, dict) and citation.get("source") == "GeckoGuard Request"
                and citation.get("endpoint") in request_endpoints]
    if len(requests) > 1:
        raise ValueError("Ambiguous input: multiple check-swap request citations")
    request_id, request = requests[0] if requests else (None, {})
    raw = request.get("rawExcerpt")
    inputs = raw if isinstance(raw, dict) else {}
    fields = {
        "record_kind": "synthetic_example" if result.get("pilotSynthetic") is True else "team_input",
        "source_mode": result["mode"],
        "request_timestamp_utc": utc_stamp(request.get("fetchedAt")),
        "verdict": result["verdict"],
        "input_mint_or_ticker": text(inputs.get("inputMint")),
        "output_mint_or_ticker": text(inputs.get("outputMint")),
        "amount_in": number(inputs.get("amountIn")),
        "quoted_amount_out": number(inputs.get("quotedAmountOut")),
    }
    fields.update({out: number(result.get(key)) for out, key in NUMERIC_FIELDS.items()})
    fields["slippage_tolerance_bps"] = None
    fields["realized_slippage_bps"] = None
    missing = [key for key, value in fields.items() if value is None]
    lineage = {"quote_request": [request_id] if request_id else []}
    for key, upstream in NUMERIC_FIELDS.items():
        ids = grounding.get(upstream)
        lineage[key] = [cid for cid in ids if isinstance(cid, str)] if isinstance(ids, list) else []
    # Retain P02's other grounded result fields under their upstream names.
    for field, ids in grounding.items():
        if field in result and field not in NUMERIC_FIELDS.values() and field not in lineage and isinstance(ids, list):
            lineage[field] = [cid for cid in ids if isinstance(cid, str)]
    evidence = {}
    for field, ids in lineage.items():
        if not ids and (field == "quote_request" or field in NUMERIC_FIELDS):
            missing.append(field + "_evidence")
        for cid in ids:
            cited = citations.get(cid)
            if not isinstance(cited, dict) or not text(cited.get("source")):
                missing.append("citation:" + cid)
                continue
            evidence[cid] = {"source": cited["source"], "fetched_at_utc": utc_stamp(cited.get("fetchedAt"))}
            if evidence[cid]["fetched_at_utc"] is None:
                missing.append("citation_time:" + cid)
    fields["field_citation_ids"] = json.dumps(lineage, ensure_ascii=False, separators=(",", ":"))
    fields["citation_sources"] = json.dumps(evidence, ensure_ascii=False, separators=(",", ":"))
    fields["missing_fields"] = "|".join(dict.fromkeys(missing))
    return fields


def csv_cell(value):
    if value is None:
        return ""
    if type(value) in (int, float):
        return str(value)
    if re.match(r"^\s*[=+\-@]|^[\r\n\t]", value):
        value = "'" + value
    return '"' + value.replace('"', '""') + '"'


def evidence_csv(payload):
    row = evidence_row(payload)
    return ",".join(row) + "\r\n" + csv_line(row)


def csv_line(row):
    return ",".join(csv_cell(value) for value in row.values()) + "\r\n"


def discover_inputs(directory):
    if not directory.exists():
        raise ValueError(f"input directory does not exist: {directory}")
    if not directory.is_dir():
        raise ValueError(f"input path is not a directory: {directory}")
    files = sorted((p for p in directory.iterdir() if p.name.casefold().endswith(".json") and p.is_file()),
                   key=lambda p: (p.name.casefold(), p.name))
    if not files:
        raise ValueError(f"no top-level *.json files in {directory}")
    return files


def invalid_constant(token):
    raise ValueError(f"invalid JSON number: {token}")


def write_csv(stream, inputs, batch, audit_rows):
    digest = hashlib.sha256()
    for index, source in enumerate(inputs, start=1):
        try:
            raw = source.read_bytes()
            row = evidence_row(json.loads(raw.decode("utf-8-sig"), parse_constant=invalid_constant))
            if batch:
                row = {"input_order": index, "source_file": source.name,
                       "source_sha256": hashlib.sha256(raw).hexdigest(), **row}
            line = csv_line(row).encode("utf-8")
        except (OSError, ValueError, OverflowError, RecursionError) as error:
            raise ValueError(f"input {index} ({source}): {error}") from error
        if index == 1:
            line = (",".join(row) + "\r\n").encode("ascii") + line
        stream.write(line)
        if audit_rows is not None:
            digest.update(line)
            audit_rows.append({key: row[key] for key in (*MANIFEST_FIELDS, "quote_deviation_bps", "missing_fields")})
    return digest.hexdigest()


def audit_summary(rows, filename, digest):
    verdicts = Counter(row["verdict"] for row in rows)
    deviations = [row["quote_deviation_bps"] for row in rows if row["quote_deviation_bps"] is not None]
    missing = [row["missing_fields"].split("|") for row in rows if row["missing_fields"]]
    return {
        "exporter_version": VERSION,
        "total_records": len(rows),
        "verdict_counts": {verdict: verdicts[verdict] for verdict in VERDICTS},
        "source_modes": Counter(row["source_mode"] for row in rows),
        "record_kinds": Counter(row["record_kind"] for row in rows),
        "quote_deviation_bps": {"count": len(deviations), "min": min(deviations, default=None),
                                "max": max(deviations, default=None), "max_abs": max(map(abs, deviations), default=None)},
        "records_with_missing_fields": len(missing),
        "missing_field_counts": Counter(field for fields in missing for field in fields),
        "output_csv_filename": filename,
        "output_csv_sha256": digest,
        "inputs": [{key: row[key] for key in MANIFEST_FIELDS} for row in rows],
    }


def markdown_cell(value):
    if value is None:
        return "n/a"
    value = html.escape(str(value)).replace("\r", r"\r").replace("\n", r"\n")
    # Keep user-supplied names inside their cells and URLs out of Markdown link syntax.
    return re.sub(r"[\\|\[\]*~\x60]", lambda match: f"&#{ord(match[0])};", value)


def markdown_table(headers, rows):
    def line(cells):
        return "| " + " | ".join(markdown_cell(cell) for cell in cells) + " |"

    return "\n".join([line(headers), line(["---"] * len(headers)), *(line(row) for row in rows)])


def markdown_summary(report):
    deviation = report["quote_deviation_bps"]
    sections = [
        "# Pre-swap evidence audit",
        f"Exporter v{VERSION} reviewed {report['total_records']} record(s).",
        markdown_table(["Output CSV", "SHA-256"], [(report["output_csv_filename"], report["output_csv_sha256"])]),
        "## Verdict counts",
        markdown_table(["Verdict", "Records"], report["verdict_counts"].items()),
        "## Source modes",
        markdown_table(["Mode", "Records"], sorted(report["source_modes"].items())),
        "## Record kinds",
        markdown_table(["Kind", "Records"], sorted(report["record_kinds"].items())),
        "## Quote deviation (bps)",
        markdown_table(["Count", "Minimum", "Maximum", "Maximum absolute"],
                       [[deviation[key] for key in ("count", "min", "max", "max_abs")]]),
        "## Missing-field frequency",
        f"{report['records_with_missing_fields']} of {report['total_records']} records have missing fields.",
        markdown_table(["Field", "Records"], sorted(report["missing_field_counts"].items())),
        "## SHA-256 file manifest",
        markdown_table(["Order", "Source file", "SHA-256", "Verdict", "Record kind", "Source mode"],
                       ([item[key] for key in MANIFEST_FIELDS] for item in report["inputs"])),
    ]
    return "\n\n".join(sections) + "\n"


def stage_file(target, cleanup):
    stream = tempfile.NamedTemporaryFile(dir=target.parent, mode="wb", prefix=".preswap-", suffix=".tmp", delete=False)
    cleanup.callback(Path(stream.name).unlink, missing_ok=True)
    return stream


def publish_new(staged, target):
    try:
        if os.name == "nt":
            os.rename(staged, target)  # Windows rename fails if the target exists.
        else:
            os.link(staged, target)  # POSIX rename would overwrite the target.
    except FileExistsError as error:
        raise FileExistsError(f"destination already exists: {target}") from error


def retract_summary(path, staged_stat):
    # A separate process may have moved or replaced our published summary.
    try:
        if os.path.samestat(staged_stat, path.lstat()):
            path.unlink()
    except FileNotFoundError:
        pass


def export_files(inputs, output, batch, summary=None):
    if summary is not None and output.resolve() == summary.resolve():
        raise ValueError("CSV and summary resolve to the same path")
    for target in (output, summary):
        if target is not None and os.path.lexists(target):
            raise FileExistsError(f"destination already exists: {target}")

    audit_rows = [] if summary is not None else None
    with ExitStack() as cleanup, ExitStack() as rollback:
        with stage_file(output, cleanup) as csv_stream:
            digest = write_csv(csv_stream, inputs, batch, audit_rows)
        if summary is not None:
            report = audit_summary(audit_rows, output.name, digest)
            content = (markdown_summary(report) if summary.suffix.casefold() == ".md" else
                       json.dumps(report, sort_keys=True, indent=2) + "\n")
            with stage_file(summary, cleanup) as summary_stream:
                summary_stream.write(content.encode("utf-8"))
            staged_stat = os.stat(summary_stream.name)
            publish_new(summary_stream.name, summary)
            rollback.callback(retract_summary, summary, staged_stat)
        # Publish the CSV last. If a competing writer won it, retract our summary.
        publish_new(csv_stream.name, output)
        rollback.pop_all()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", action="version", version=f"geckoguard-evidence-exporter {VERSION}")
    parser.add_argument("--batch", action="store_true", help="Export a row per input in argument order with source references")
    parser.add_argument("--input-dir", type=Path, metavar="DIR", help="Batch export the top-level JSON files in DIR")
    parser.add_argument("--summary", type=Path, metavar="PATH", help="New batch audit report (.md for Markdown, otherwise JSON)")
    parser.add_argument("input", type=Path, nargs="*", help="One saved JSON result per file")
    parser.add_argument("output", type=Path, help="New CSV file")
    args = parser.parse_intermixed_args()
    batch = args.batch or args.input_dir is not None
    if args.input_dir is not None and args.input:
        parser.error("--input-dir cannot be combined with individual input files")
    if args.input_dir is None and not args.input:
        parser.error("supply at least one input file or use --input-dir")
    if not batch and len(args.input) != 1:
        parser.error("Use --batch with multiple inputs")
    if args.summary is not None and not batch:
        parser.error("--summary requires --batch or --input-dir")
    try:
        inputs = discover_inputs(args.input_dir) if args.input_dir is not None else args.input
        export_files(inputs, args.output, batch, args.summary)
    except (OSError, ValueError, OverflowError, RuntimeError) as error:
        parser.exit(1, f"Export failed: {error}\n")
    print(f"Wrote {len(inputs)} pre-swap evidence row(s).", file=sys.stderr)


if __name__ == "__main__":
    main()
