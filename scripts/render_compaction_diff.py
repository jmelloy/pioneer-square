#!/usr/bin/env python3
"""Render a private, offline comparison from exported compaction API audit payloads.

Usage: python scripts/render_compaction_diff.py AUDIT_DIRECTORY OUTPUT.html
Each API call must have ID/request.json[.gz] and ID/response.json[.gz].
Only compaction calls from one conversation are accepted. No network requests are made.
"""

from __future__ import annotations

import argparse
import gzip
import html
import json
import os
import tempfile
from pathlib import Path


def read_json(path: Path) -> dict:
    data = path.read_bytes()
    return json.loads(gzip.decompress(data) if path.suffix == ".gz" else data)


def load_calls(directory: Path) -> list[dict]:
    calls = []
    for path in sorted(directory.glob("*/request.json*"), key=lambda p: int(p.parent.name)):
        request = read_json(path)
        if "Compress historical conversation evidence" not in json.dumps(request.get("system")):
            continue
        response_path = path.with_name("response" + path.name.removeprefix("request"))
        response = read_json(response_path)
        source = json.loads(request["messages"][0]["content"])
        text = "".join(block.get("text", "") for block in response["content"])
        if response.get("stop_reason") != "end_turn":
            raise ValueError(f"Incomplete summary in {response_path}")
        summary = json.loads(text)
        calls.append(
            {
                "id": path.parent.name,
                "conversation_id": request["conversation_id"],
                "source": source,
                "summary": summary,
                "summary_text": text,
            }
        )
    if not calls:
        raise ValueError("No complete compaction calls found")
    if len({call["conversation_id"] for call in calls}) != 1:
        raise ValueError("Export one conversation at a time")
    return calls


def escape(value: object) -> str:
    return html.escape(str(value), quote=True)


def render_summary(summary: dict, available: set[int]) -> str:
    sections = []
    for name, items in summary.items():
        entries = []
        for item in items:
            links = " ".join(
                f'<a href="#turn-{int(turn_id)}" data-source="{int(turn_id)}">#{int(turn_id)}</a>'
                if turn_id in available
                else f'<span title="Source not included in this export">#{escape(turn_id)} (not exported)</span>'
                for turn_id in item["source_ids"]
            )
            entries.append(f'<li>{escape(item["text"])}<div class="citations">{links}</div></li>')
        sections.append(
            f"<h3>{escape(name.replace('_', ' ').title())}</h3><ul>{''.join(entries)}</ul>"
        )
    return "".join(sections)


def render(calls: list[dict]) -> str:
    turns = {}
    for call in calls:
        for turn in call["source"]["new_source"]:
            if turn["id"] in turns and turns[turn["id"]] != turn:
                raise ValueError(f"Conflicting source #{turn['id']}")
            turns[turn["id"]] = turn
    available = set(turns)
    source_chars = sum(
        len(json.dumps({"role": t["role"], "content": t["content"]})) for t in turns.values()
    )
    candidates = []
    for call in calls:
        if call["source"].get("prior_summary") is not None:
            candidates = [call]
            continue
        ids = {turn["id"] for turn in call["source"]["new_source"]}
        for candidate in candidates[:]:
            previous_ids = {turn["id"] for turn in candidate["source"]["new_source"]}
            if previous_ids <= ids:
                candidates.remove(candidate)
            elif ids & previous_ids:
                raise ValueError("Independent summary candidates have overlapping source ranges")
        candidates.append(call)
    summary_chars = sum(len(call["summary_text"]) for call in candidates)
    reduction = f"{100 * (1 - summary_chars / source_chars):.1f}%" if source_chars else "n/a"
    messages = []
    for turn_id, turn in sorted(turns.items()):
        content = turn["content"]
        text = content if isinstance(content, str) else json.dumps(content, indent=2)
        timestamp = f" · {escape(turn['created_at'])}" if turn.get("created_at") else ""
        messages.append(
            f'<article id="turn-{int(turn_id)}" tabindex="-1"><h3>#{int(turn_id)} '
            f"{escape(turn['role'])}{timestamp}</h3><pre>{escape(text)}</pre></article>"
        )
    prior = calls[0]["source"].get("prior_summary")
    prior_html = (
        "<details><summary>Prior summary supplied to the first exported chunk</summary>"
        f"<pre>{escape(json.dumps(prior, indent=2))}</pre></details>"
        if prior
        else ""
    )
    candidate_html = "".join(
        f'<div class="summary"><h3>Call #{escape(call["id"])} · '
        f"{len(call['source']['new_source'])} new messages</h3>"
        f"<p>Exported source #{int(call['source']['new_source'][0]['id'])}–"
        f"#{int(call['source']['new_source'][-1]['id'])}</p>"
        f"{render_summary(call['summary'], available)}</div>"
        for call in candidates
    )
    intermediate = "".join(
        f"<details><summary>Call #{escape(call['id'])} · "
        f"{len(call['source']['new_source'])} new messages</summary>"
        f"{render_summary(call['summary'], available)}</details>"
        for call in calls
        if call not in candidates
    )
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'">
<title>Conversation {int(calls[-1]["conversation_id"])} — compaction comparison</title>
<style>
*{{box-sizing:border-box}}body{{margin:0;background:#10151d;color:#e0e6ef;font:15px/1.55 system-ui,sans-serif}}
header{{padding:20px 26px;border-bottom:1px solid #364153}}h1{{font-size:23px;margin:0 0 8px}}
p{{margin:8px 0}}.note{{color:#e9c98e}}a{{color:#9cc7ff}}button{{font:inherit;cursor:pointer}}
main{{display:grid;grid-template-columns:1fr 1fr}}section{{min-width:0;padding:0 20px 24px}}
section+section{{border-left:1px solid #364153}}h2{{position:sticky;top:0;margin:0 -20px 16px;padding:12px 20px;background:#1d2937;z-index:1;font-size:18px}}
article,details{{border:1px solid #364153;border-radius:6px;margin:12px 0;padding:12px}}
article{{background:#271c22;scroll-margin-top:65px}}article:target,.selected{{outline:3px solid #ffd479}}
article h3{{margin:0;font-size:14px;color:#f6aeb6}}pre{{white-space:pre-wrap;overflow-wrap:anywhere;font:13px/1.6 ui-monospace,monospace}}
.summary{{background:#162c25;border:1px solid #3a6450;padding:0 16px 12px;border-radius:6px}}
.summary h3{{color:#a1e4bd}}li{{margin-bottom:14px}}.citations{{font:12px/1.8 ui-monospace,monospace;overflow-wrap:anywhere}}
summary{{cursor:pointer}}@media(min-width:850px){{section{{height:75vh;overflow:auto}}}}
@media(max-width:849px){{main{{grid-template-columns:1fr}}section+section{{border-left:0}}}}
</style></head><body>
<header><h1>Conversation {int(calls[-1]["conversation_id"])} — source ↔ summary</h1>
<p>{len(turns)} exported source messages · {len(calls)} successful summary calls ·
{source_chars:,} → {summary_chars:,} characters ({reduction} smaller).</p>
<p class="note">Summary candidates, not proof of a published checkpoint. Independent windows appear separately;
rolling calls replace earlier intermediate candidates in this view. This export does not include
unsummarized later messages or the full conversation. Source IDs identify evidence; citations are not
an exhaustive list of replaced messages. Checkpoint coverage determines replacement.</p>
<p>Click a citation to reveal its source on the left. <button id="clear">Clear highlight</button>
Private production content — do not publish this file.</p></header>
<main><section aria-label="Original conversation"><h2>− Original source</h2>{prior_html}{"".join(messages)}</section>
<section aria-label="Summarized content"><h2>+ Summary candidates</h2>
{candidate_html}
<h3>Earlier intermediate summaries</h3>{intermediate}</section></main>
<script>
document.querySelectorAll('[data-source]').forEach(link => link.addEventListener('click', () => {{
 document.querySelectorAll('.selected').forEach(item => item.classList.remove('selected'));
 const source = document.getElementById('turn-' + link.dataset.source);
 source.classList.add('selected'); source.focus({{preventScroll:true}});
}}));
document.getElementById('clear').addEventListener('click', () => {{
 document.querySelectorAll('.selected').forEach(item => item.classList.remove('selected'));
 history.replaceState(null, '', location.pathname);
}});
</script></body></html>"""


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("audit_directory", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    page = render(load_calls(args.audit_directory))
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=args.output.parent, delete=False
    ) as output:
        temporary = Path(output.name)
        try:
            output.write(page)
            output.close()
            os.replace(temporary, args.output)
        finally:
            temporary.unlink(missing_ok=True)
    print(args.output)


if __name__ == "__main__":
    main()
