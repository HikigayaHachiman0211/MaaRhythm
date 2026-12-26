# Holodori chart library

The converter can build a separate ZIP library so the Android APK does not need to grow with every chart update. A catalog maps Japanese song titles and difficulty levels to the IDs entered in AutoLive.

From a local Japanese master-data snapshot, download and convert every listed Easy, Normal, Hard and Expert chart, then build the ZIP:

```powershell
python -m tools.download_holodori_sonolus --metadata-dir debug/research/holodori-db-jpn-diff --output debug/research/sonolus-library --report debug/research/sonolus-download-report.json
python -m tools.import_holodori_sonolus debug/research/sonolus-library --metadata-dir debug/research/holodori-db-jpn-diff --reference-dir debug/research/hololivedream-optimizer/public/data --allow-unverified-timeline --charts-dir debug/chart-investigation/library-pass1
python -m tools.package_holodori_library --metadata-dir debug/research/holodori-db-jpn-diff --charts-dir debug/chart-investigation/library-pass1 --output dist/HolodoriCharts-jpn.zip
```

The 2026-12-26 snapshot from HolodoriDB commit `51d9af0` (enriched with `holodori-archive` rev `134` / game `v1.3.100`) lists 261 songs and 1044 charts. The 8 entries missing in the earlier 2026-11-27 snapshot (`m0365`, `m0366`, `m0368`, `m0408`, `m0409` Expert; `m0549` Expert and Hard; `m0550` Expert) are now filled. Only 2 entries fail validation upstream (`m0382` Expert has 0 playable notes; `m0382` Easy has out-of-bounds note geometry `lane=6, size=6/12`), so the pack contains 1042 usable charts. Of those, 763 match independent scoring timelines; 279 are explicitly marked `timeline_verified: false`. All 1042 packaged charts passed short-MP3 duration auditing with 0 anomalies. Inspect `unavailable-charts.csv` and the `.report.json` sidecar before treating the package as complete. The archive contains root-level `<song ID>_<difficulty>.json` files, `catalog.csv` (with per-difficulty availability and bilingual/artist metadata), and the missing-chart list. In the Android AutoLive Song ID field, use the folder button and choose the ZIP to import it in one operation (ZIP import limit raised to 5000 charts).

This snapshot is Japanese master data and is not guaranteed to include the latest server changes. Chart data is copyrighted game content; only download and use data you are authorized to access. Source links and hashes are retained per chart.

For a standalone Windows build, pass the same ZIP to the builder with `--chart-library`. The build validates every chart before placing it under `data/charts/holodori/`, which the desktop app uses by default.
