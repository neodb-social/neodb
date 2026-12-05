"""Finish a docs build: fill the server list and write the JSON-LD context.

Run after `zensical build`, from the repo root: `python misc/docs/postbuild.py`.
Zensical does not run MkDocs hooks, so this replaces the old build hook.
"""

import html
import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
NS_CONTEXT_SOURCE = ROOT / "takahe/core/neodb_context.py"
SERVERS_SOURCE = ROOT / "docs/servers.json"
PLACEHOLDER = "{servers}"


def ns_context() -> dict:
    spec = importlib.util.spec_from_file_location("neodb_context", NS_CONTEXT_SOURCE)
    assert spec and spec.loader
    terms = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(terms)
    # Outbound posts merge the two term sets the same way. "as" only lets
    # "sensitive" expand; unprefixed AS terms still need the AS context.
    return {
        "@context": {
            "as": terms.ACTIVITYSTREAMS + "#",
            **terms.JOURNAL_TERMS,
            **terms.POST_TERMS,
        }
    }


def server_cards(servers: list[dict]) -> str:
    cards = []
    for s in servers:
        host = html.escape(s["host"])
        name = html.escape(s.get("name", s["host"]))
        tags = "".join(
            f'<span class="nd-tag nd-tag-{html.escape(t)}">{html.escape(t)}</span>'
            for t in s.get("label", [])
        )
        meta = " ".join(html.escape(lang).upper() for lang in s.get("language", []))
        admin = ", ".join(html.escape(a) for a in s.get("admin", []))
        if admin:
            meta += f" &middot; admin {admin}"
        desc = html.escape(s.get("description", ""))
        cards.append(
            f'<a class="nd-server" href="https://{host}">'
            f'<span class="nd-server-head"><strong>{name}</strong>{tags}</span>'
            f'<span class="nd-server-host">{host}</span>'
            f'<span class="nd-server-desc">{desc}</span>'
            f'<span class="nd-server-meta">{meta}</span></a>'
        )
    return f'<div class="nd-servers">{"".join(cards)}</div>'


def server_text(servers: list[dict]) -> str:
    return " ".join(
        f"{s.get('name', s['host'])} {s['host']} {s.get('description', '')}"
        for s in servers
    )


def fill_servers(site: Path) -> None:
    servers = json.loads(SERVERS_SOURCE.read_text(encoding="utf-8"))["servers"]
    page = site / "servers/index.html"
    content = page.read_text(encoding="utf-8")
    block = f"<p>{PLACEHOLDER}</p>"
    if block not in content:
        sys.exit(f"{page}: {block} not found")
    page.write_text(content.replace(block, server_cards(servers)), encoding="utf-8")

    index = site / "search.json"
    if index.exists():
        data = json.loads(index.read_text(encoding="utf-8"))
        text = server_text(servers)
        for item in data.get("items", []):
            if PLACEHOLDER in item.get("text", ""):
                item["text"] = item["text"].replace(PLACEHOLDER, text)
        index.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def main() -> None:
    site = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "site"
    fill_servers(site)
    with open(site / "ns.jsonld", "w", encoding="utf-8") as f:
        json.dump(ns_context(), f, indent=2)
        f.write("\n")


if __name__ == "__main__":
    main()
