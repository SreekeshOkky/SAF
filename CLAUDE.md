## Knowledge graph
`knowledge-graph/` is an Obsidian vault that describes this repo. Start at `knowledge-graph/Home.md`.
- Before changing code, read the notes that list it or its folder: `grep -rl "<path>" knowledge-graph`.
- Before relying on the vault, run `uv run scripts/graph_sync.py --check`. If a note and the code disagree, trust the code and fix the note.
- In the same change as the code, edit notes that no longer match, add or remove notes for new or deleted files, then run `uv run scripts/graph_sync.py`.
- Don't edit `depends_on`, `tested_by` or `tests` by hand; the script writes them.
