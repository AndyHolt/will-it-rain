# Synthetic pipeline email previews

These reports are **synthetic**. They use fixed, invented timestamps, metrics, job IDs and `.invalid` addresses. They do not demonstrate live log delivery, Vertex retrieval or Resend reception.

Review text or download/open the HTML files locally before approving the reporter PR. Subjects use `Pipeline <state> — preview-<outcome>`; sender and recipient are synthetic `.invalid` addresses:

| Outcome | Plain text | HTML |
| --- | --- | --- |
| Baseline-gated success | [text](baseline-gated.txt) | [HTML](baseline-gated.html) |
| Registered, not promoted | [text](registered-not-promoted.txt) | [HTML](registered-not-promoted.html) |
| Promoted | [text](promoted.txt) | [HTML](promoted.html) |
| Failed (no report artifacts) | [text](failed.txt) | [HTML](failed.html) |
| Cancelled (no report artifacts) | [text](cancelled.txt) | [HTML](cancelled.html) |

Regenerate without credentials, GCP access, or sending mail:

```sh
uv run --package pipeline-reporter python scripts/preview-pipeline-report.py
```

To render without rewriting the tracked previews, pass `--output-dir /tmp/pipeline-report-previews`. The Python tests check that the tracked examples match the renderer.

The HTML uses inline, email-compatible sRGB approximations of the frontend's light palette (`frontend/src/index.css`): white cards, near-black text, muted grey surfaces and labels, fine grey borders, a green success badge, a red failure badge, and a neutral cancellation badge. It names the frontend's Inter Variable font first, then falls back to installed system sans fonts. No web stylesheet or remote font is loaded. Browser previews show the intended design, but they cannot establish how every mail client will render it (especially automatic dark-mode colour changes).
