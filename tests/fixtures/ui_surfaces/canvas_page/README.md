# Canvas fixtures

Shared by the page's tests, the dev harness, the app and the gateway.

| File | What it is |
|---|---|
| `sample-document.json` | A document with every kind, an unknown kind (`stroke`), unknown fields (`x_reviewed_by`, `x_style`, `points`), `data`, and `engine_data` from an engine nobody here knows. |
| `sample-facts.json` | Facts for that document: one healthy card, one stale card. `c_bead` has no entry on purpose, so it must draw as stale. |
| `facts-update.json` | A partial `facts` update. |
| `ops-sequence.json` | Operation batches with the expected result of each, batches that must be refused, and the two hints. |
| `sample-theme.json` | A light and a dark `theme`. |
| `sample-images.json` | `image_id` to data URL (1 pixel PNGs). `img_extra_2` is not placed in the document. |
