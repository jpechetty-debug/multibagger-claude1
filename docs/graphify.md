# Exploring the Sovereign Research Terminal

Run Graphify from the Git repository root, one directory above `Newmultibagger-main`. The application directory has an independent, older index. The [root configuration](../.graphifyignore) covers backend and frontend code, tests, operational scripts and build configuration. The CLI and report generator still import code under `legacy/`.

## Refresh and explore

The local workflow was verified with Graphify 0.9.114. It uses code extraction and requires no model key.

```powershell
graphify update .
graphify path "run_full_scan_local" "finalize_scan"
graphify path "save_multibaggers" "_persist_snapshot"
graphify path "build_training_targets" "_label_prices"
graphify path "stock_signal_fields" "assess_stock_freshness"
```

The examples trace the current scan, persistence, label construction and freshness paths. For ambiguous names such as `get_db_connection`, check the source path. For inferred links or framework dispatch, use CodeGraph to confirm the current implementation.

| Local output under `graphify-out/` | Use |
| --- | --- |
| `graph.html` | Explore related communities. Large graphs open in a grouped view. |
| `GRAPH_REPORT.md` | Check the source commit, extraction totals and connected symbols. |
| `GRAPH_TREE.html` | Navigate by file and inspect individual symbols. |
| `Multibagger-claude-callflow.html` | Follow calls across modules. |
| `graph.json` | Query the complete graph. |

Refresh the optional views after source changes.

```powershell
graphify tree --root . --label "Sovereign Research Terminal"
graphify export callflow-html --graph graphify-out/graph.json --output graphify-out/Multibagger-claude-callflow.html --lang en
```

## Refresh CodeGraph and locate regression coverage

Run from the repository root. Both existing CodeGraph indexes can be synchronized
without installing anything or changing their scope.

```powershell
codegraph sync .
codegraph sync Newmultibagger-main
codegraph status .
codegraph status Newmultibagger-main
codegraph affected --path Newmultibagger-main db/repository.py worker/scanning.py modules/target_engineering.py modules/data_layer/data_freshness.py
```

Use the test list returned by `affected` to select checks for a local change.
Run the complete offline suite from `Newmultibagger-main` with
`python scripts/run_regressions.py` before merging cross-module changes.


## Keeping the index clean

- Generated graphs and curated community names are local. Keep `.graphify_labels.json` and `.graphify_labels.json.sig` together when backing up a graph. A fresh clone gets automatic names on its first build.
- Graphify reads saved queries under `graphify-out/memory/` even when Markdown is excluded. Keep historical query exports outside that directory for a code-only graph.
- After an ordinary update, run the same command again. With unchanged inputs it should report no relevant changes. If unrelated symbols remain after a scope change, compare the report and source paths with a clean build before replacing the existing graph.
- For a separate trial build in PowerShell, use a fresh output directory in a session where `GRAPHIFY_OUT` is unset.

```powershell
$env:GRAPHIFY_OUT = "graphify-out/trial-$([guid]::NewGuid())"
try {
    graphify update .
    graphify path "save_multibaggers" "_write_fundamentals_snapshot"
    Get-Content "$env:GRAPHIFY_OUT/GRAPH_REPORT.md" -TotalCount 16
} finally {
    Remove-Item Env:GRAPHIFY_OUT
}
```
