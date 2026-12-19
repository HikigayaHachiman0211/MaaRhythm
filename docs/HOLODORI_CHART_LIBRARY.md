# Holodori chart library

The converter can build a separate ZIP library so the Android APK does not need to grow with every chart update. A catalog maps Japanese song titles and difficulty levels to the IDs entered in AutoLive.

From a local Japanese master-data snapshot, download and convert every listed Easy, Normal, Hard and Expert chart, then build the ZIP:

```powershell
python -m tools.download_holodori_sonolus --metadata-dir debug/research/holodori-db-jpn-diff --output debug/research/sonolus-library --report debug/research/sonolus-download-report.json
python -m tools.import_holodori_sonolus debug/research/sonolus-library --metadata-dir debug/research/holodori-db-jpn-diff --reference-dir debug/research/hololivedream-optimizer/public/data --allow-unverified-timeline --charts-dir debug/chart-investigation/library-pass1
python -m tools.package_holodori_library --metadata-dir debug/research/holodori-db-jpn-diff --charts-dir debug/chart-investigation/library-pass1 --output dist/HolodoriCharts-jpn.zip
```

The 2026-11-27 snapshot from HolodoriDB commit `45316bc` lists 245 songs and 980 charts. The current Sonolus source returns empty note data for 8 entries (`m0365`, `m0366`, `m0368`, `m0408`, `m0409` Expert; `m0549` Expert and Hard; `m0550` Expert), so the pack contains 972. Of those, 763 match independent scoring timelines; 209 are explicitly marked `timeline_verified: false`. Inspect `unavailable-charts.csv` and the `.report.json` sidecar before treating the package as complete. The archive contains root-level `<song ID>_<difficulty>.json` files, `catalog.csv` (with per-difficulty availability), and the missing-chart list. In the Android AutoLive Song ID field, use the folder button and choose the ZIP to import it in one operation.

This snapshot is Japanese master data and is not guaranteed to include the latest server changes. Chart data is copyrighted game content; only download and use data you are authorized to access. Source links and hashes are retained per chart.

For a standalone Windows build, pass the same ZIP to the builder with `--chart-library`. The build validates every chart before placing it under `data/charts/holodori/`, which the desktop app uses by default.
