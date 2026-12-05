import importlib.util
import json
from pathlib import Path

NS_CONTEXT_SOURCE = "takahe/core/neodb_context.py"


def ns_context(root: Path) -> dict:
    spec = importlib.util.spec_from_file_location(
        "neodb_context", root / NS_CONTEXT_SOURCE
    )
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


def on_post_build(config, **kwargs):
    root = Path(config.config_file_path).parent
    with open(Path(config.site_dir) / "ns.jsonld", "w") as f:
        json.dump(ns_context(root), f, indent=2)
        f.write("\n")


def on_page_markdown(markdown, page, config, **kwargs):
    if page.url == "servers/":
        with open(config.docs_dir + "/servers.json") as f:
            servers = json.load(f)
            m = ""
            for s in servers["servers"]:
                host = s["host"]
                name = s.get("name", host)
                admin = s.get("admin", [])
                label = s.get("label", [])
                language = s.get("language", [])
                description = s.get("description", "")
                m += f" - **[{name}](https://{host})**"
                if label:
                    m += f" {' '.join([f'`{a}`' for a in label])}"
                if language:
                    m += f" {' '.join([f'`{a}`' for a in language])}"
                if description:
                    m += f"  \n  {description}"
                if admin:
                    m += f"  \n  admin: {', '.join([f'`{a}`' for a in admin])}"
                m += "\n"
            return markdown.replace("{servers}", m)
