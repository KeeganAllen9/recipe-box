#!/usr/bin/env python3
"""Answer the questions ingest.py asks when it runs with RECIPE_ASK=relay (the cloud run, see CLOUD_RUN.md).

    python tools/relay.py pending          list questions waiting for an answer, with their prompt and pictures
    python tools/relay.py show N           print question N in full: pictures, prompt and the JSON schema
    python tools/relay.py answer N FILE    check FILE (JSON, or - for stdin) against N's schema and hand it over

The answer must be the JSON the prompt asks for and nothing else. It's checked against the schema before it is
handed over, so a missing key or a wrong type is refused with the reason, and can be fixed and sent again.
"""
import json, os, sys, tempfile
from pathlib import Path

RELAY_DIR = Path(os.environ.get("RECIPE_RELAY_DIR", tempfile.gettempdir())) / "recipe-relay"


def problems(v, schema, at="answer"):
    t = schema.get("type")
    kinds = {"object": dict, "array": list, "string": str, "boolean": bool, "integer": int, "number": (int, float)}
    if t in kinds and (not isinstance(v, kinds[t]) or (t in ("integer", "number") and isinstance(v, bool))):
        return [f"{at} should be a {t}, got {type(v).__name__}"]
    out = []
    if "enum" in schema and v not in schema["enum"]:
        out.append(f"{at} must be one of {schema['enum']}")
    if t == "object":
        for k in schema.get("required", []):
            if k not in v:
                out.append(f"{at} is missing '{k}'")
        for k, sub in (schema.get("properties") or {}).items():
            if k in v:
                out += problems(v[k], sub, f"{at}.{k}")
    if t == "array" and "items" in schema:
        for i, x in enumerate(v):
            out += problems(x, schema["items"], f"{at}[{i}]")
    return out


def qdir(n):
    d = RELAY_DIR / f"{int(n):04d}"
    if not d.is_dir():
        sys.exit(f"No question {n} in {RELAY_DIR}")
    return d


def describe(d, full):
    req = json.loads((d / "request.json").read_text("utf-8"))
    prompt = (d / "prompt.txt").read_text("utf-8")
    print(f"=== question {d.name} (model the pipeline asked for: {req['model']})")
    for p in req["pictures"]:
        print(f"picture: {d / p}")
    print(f"prompt: {d / 'prompt.txt'}  ({len(prompt)} chars)")
    if full:
        print("\n" + prompt + "\n\nschema:\n" + json.dumps(json.loads((d / "schema.json").read_text("utf-8"))))
    else:
        print("  " + prompt.strip().splitlines()[0][:160])


def main():
    if len(sys.argv) < 2 or sys.argv[1] not in ("pending", "show", "answer"):
        sys.exit(__doc__)
    cmd = sys.argv[1]
    if cmd == "pending":
        qs = sorted(d for d in RELAY_DIR.glob("[0-9]*") if d.is_dir() and not (d / "answer.json").exists()) \
            if RELAY_DIR.exists() else []
        if not qs:
            print("No questions waiting.")
        for d in qs:
            describe(d, full=False)
        return
    d = qdir(sys.argv[2])
    if cmd == "show":
        describe(d, full=True)
        return
    src = sys.argv[3] if len(sys.argv) > 3 else "-"
    text = sys.stdin.read() if src == "-" else Path(src).read_text("utf-8")
    try:
        v = json.loads(text)
    except json.JSONDecodeError as e:
        sys.exit(f"Not valid JSON: {e}")
    bad = problems(v, json.loads((d / "schema.json").read_text("utf-8")))
    if bad:
        sys.exit("Refused, doesn't match the schema:\n- " + "\n- ".join(bad))
    if (d / "answer.json").exists():
        sys.exit(f"Question {d.name} is already answered.")
    tmp = d / ".answer.tmp"
    tmp.write_text(json.dumps(v, ensure_ascii=False), encoding="utf-8")
    tmp.rename(d / "answer.json")
    print(f"Answered question {d.name}.")


if __name__ == "__main__":
    main()
