# GeckoGuard Offline Evidence Exporter

Turn a saved GeckoGuard P02 pre-swap result into one reviewable CSV row. Batch exports link each row to its original JSON bytes and can include a Markdown or JSON audit summary. Version 1.0.0 runs locally with Python 3.10 and its standard library. It needs no credentials, package installation or network connection.

## Quickstart

Run these commands from the extracted release or source directory. Choose fresh output paths for each run.

```powershell
# One result, in the original 16-column format
py -3.10 -X utf8=0 -B export_preswap.py examples/synthetic-preswap.json one.csv

# Explicit batch, in argument order
py -3.10 -X utf8=0 -B export_preswap.py --batch examples/synthetic-preswap.json examples/synthetic-improved-quote.json pair.csv

# All top-level JSON files in a folder, with a Markdown audit report
py -3.10 -X utf8=0 -B export_preswap.py --input-dir examples --summary audit.md all.csv

# A machine-readable summary for selected files
py -3.10 -X utf8=0 -B export_preswap.py --batch examples/synthetic-allow-p02-shape.json --summary audit.json allow.csv

py -3.10 -X utf8=0 -B export_preswap.py --version
```

Each input must contain one P02 `check-swap` result, either directly or inside an MCP `structuredContent` object. Directory discovery includes case-insensitive `.json` filenames, orders them by case-folded name with exact name as the tiebreaker, and skips subdirectories. Keep JSON summaries outside input directories used for future runs.

## Read an evidence row

The request citation supplies the UTC timestamp, token identifiers, input amount and proposed output. P02 supplies the verdict, reference output, signed quote deviation and liquidity impact. A quote of 199.5 against a reference of 200 is 25 bps below reference. A quote of 201 gives −50 bps. Liquidity impact is trade size divided by observed pool liquidity, expressed as a percentage. [Two-row example CSV](examples/synthetic-batch.csv)

- **Missing values.** Empty cells and the `missing_fields` column identify unavailable values or evidence. P02 describes a proposed swap, so configured slippage tolerance and realized slippage are always empty. A measured zero stays numeric.
- **Grounding.** `field_citation_ids` maps fields to IDs in the saved JSON. Additional grounded P02 fields retain their upstream names. `citation_sources` records the referenced sources and UTC timestamps. Use the original JSON to inspect calculation inputs, policy settings and RPC evidence. Raw excerpts and endpoints stay in that file.
- **Synthetic and recorded inputs.** All three bundled examples are invented, marked `pilotSynthetic: true` and labeled `SNAPSHOT`. The full ALLOW example has 12 bps of deviation and 0.18% liquidity impact. Other files receive `team_input` unless the result carries the synthetic marker. Source mode (`SNAPSHOT`, `LIVE_PUBLIC` or `LIVE_PRO`) is copied from the saved result. These labels report what the file says. [Full synthetic P02 example](examples/synthetic-allow-p02-shape.json)

## Verify a batch

Batch rows add the 1-based input order, source basename and SHA-256 of the original file bytes, including any UTF-8 BOM. Repeated arguments produce distinct rows. The UTF-8 CSV uses CRLF, quotes text, escapes embedded quotes and prefixes formula-like text with an apostrophe.

`--summary` uses Markdown for a `.md` path and pretty JSON otherwise. Both include verdict, source-mode and record-kind counts, signed deviation extrema and maximum magnitude, per-field missing counts, an ordered input manifest and the SHA-256 of the exact CSV bytes. Verify a file locally with `Get-FileHash -Algorithm SHA256 <path>`. A matching digest establishes byte identity. The source provider and verdict are assertions in the saved JSON.

The exporter validates the batch and stages complete files before publishing. It requires distinct, unused output paths and publishes each file exclusively. With a summary, the CSV appears last. If publication loses a race, the exporter retracts its own summary and removes its temporary files. Publication across two paths uses two filesystem operations, so an abrupt process termination between them can leave a complete summary alone.

## Test and rebuild

```powershell
py -3.10 -X utf8=0 -B -m unittest -v test_export
```

From a source checkout, rebuild the allowlisted release archive with the command below. Its members have fixed timestamps and POSIX permissions.

```powershell
py -3.10 -X utf8=0 -B scripts/build_release.py
```

## License and commercial availability

The offline bring-your-own-file CLI is available under the MIT License. The proposed $49/month managed team tier is gated until after the Long Tail Hackathon freeze on December 15, 2026 at 15:59 PT and completion of the provider-rights, cost and customer-data checks. [License](LICENSE) · [Commercial checklist](COMMERCIAL_CHECKLIST.md)
