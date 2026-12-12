#!/usr/bin/env python3
"""Show configured T3 targets. No provider calls, quotas or dispatch decisions."""
import argparse
import json
from pathlib import Path

TIERS = ("light", "mid", "standard", "heavy")
CONFIG = Path.home() / ".config/t3-collab/config.json"


def target(models, spec, override=None):
    if isinstance(spec, str):
        alias, _, tier = spec.partition(".")
        tier = override or tier or "standard"
        if tier not in TIERS or tier not in models[alias]:
            raise ValueError("missing or invalid tier: %s.%s" % (alias, tier))
        entry = models[alias][tier]
        provider = models[alias]["provider"]
    elif isinstance(spec, dict) and not override:
        alias, tier, entry, provider = None, None, spec, spec["provider"]
    else:
        raise ValueError("expected alias[.tier] or a direct target without a tier override")
    model, options = entry["model"], entry.get("options", {})
    if not all(isinstance(v, str) and v.strip() for v in (provider, model)) or not isinstance(options, dict):
        raise ValueError("invalid provider, model or options")
    return {"alias": alias, "tier": tier, "target": {
        "providerInstanceId": provider, "model": model, "options": options,
    }}


def resolve(config, selector=None, tier=None):
    if config["version"] != 1:
        raise ValueError("expected config version 1")
    models, workflow = config["models"], config["workflow"]
    roles = {name: workflow[name] for name in ("council", "verify") if name in workflow}
    for group in ("implement", "patrol"):
        for name, spec in workflow.get(group, {}).items():
            roles[group + "." + name] = spec
    if "implement" in workflow and "claude" in models:
        roles.setdefault("implement.ui", "claude.standard")
    if selector and selector not in roles:
        if selector.partition(".")[0] in models:
            return [target(models, selector, tier)]
        raise ValueError("unknown role or alias: " + selector)
    result = {}
    for name in ([selector] if selector else roles):
        specs = roles[name]
        if name in ("council", "verify"):
            if not isinstance(specs, list) or not specs:
                raise ValueError("expected a non-empty list for " + name)
        else:
            specs = [specs]
        result[name] = [target(models, spec, tier) for spec in specs]
    return result[selector] if selector else result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("selector", nargs="?", help="workflow path or alias[.tier]")
    parser.add_argument("--tier", choices=TIERS, help="explicit override for the selected role")
    parser.add_argument("--config", type=Path, default=CONFIG)
    args = parser.parse_args()
    if args.tier and not args.selector:
        parser.error("--tier needs a selector")
    try:
        config = json.loads(args.config.read_text(encoding="utf-8"))
        print(json.dumps(resolve(config, args.selector, args.tier), ensure_ascii=False, indent=2))
    except (ValueError, TypeError, KeyError, AttributeError, OSError) as exc:
        parser.error("%s: %s" % (args.config, exc))


if __name__ == "__main__":
    main()
