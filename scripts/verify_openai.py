#!/usr/bin/env python3
"""Run a single synthetic-text streaming probe against a live Literature Lab instance."""
import argparse
import json
import sys

import httpx


def main() -> int:
    parser = argparse.ArgumentParser(description="Verify OpenAI API generation end-to-end with synthetic text.")
    parser.add_argument("--base-url", default="http://127.0.0.1:8765", help="Literature Lab base URL")
    parser.add_argument("--model", default="", help="Optional model ID to select before testing")
    parser.add_argument("--prompt", default="Reply with the single word hello.", help="Synthetic test prompt")
    args = parser.parse_args()

    with httpx.Client(base_url=args.base_url, timeout=60.0) as client:
        st_resp = client.get("/api/status")
        st_resp.raise_for_status()
        st = st_resp.json()
        oa = st.get("openai") or {}
        print("Status:", json.dumps(oa, ensure_ascii=False))
        if st.get("provider") != "openai" or not oa.get("configured"):
            print("OpenAI API provider is not configured.", file=sys.stderr)
            return 2

        cat_resp = client.get("/api/llm/models")
        if cat_resp.status_code != 200:
            print(f"GET /api/llm/models failed ({cat_resp.status_code}): {cat_resp.text}", file=sys.stderr)
            return 3
        catalog = cat_resp.json()
        models = catalog.get("models") or []
        print(f"Available models ({len(models)}):", ", ".join(m["slug"] for m in models))
        if not models and not args.model.strip():
            print("No generation models returned; specify --model.", file=sys.stderr)
            return 4

        chosen = args.model.strip() or (catalog.get("selected_model") if catalog.get("selected_valid") else "")
        if not chosen:
            chosen = models[0]["slug"]
        if args.model.strip() or not catalog.get("selected_valid"):
            sel_resp = client.put("/api/llm/model", json={"model": chosen})
            if sel_resp.status_code != 200:
                print(f"PUT /api/llm/model failed ({sel_resp.status_code}): {sel_resp.text}", file=sys.stderr)
                return 5
            print(f"Selected model: {chosen}")

        with client.stream("POST", "/api/llm/test-stream", json={"prompt": args.prompt}) as resp:
            if resp.status_code != 200:
                body = resp.read().decode(errors="replace")
                print(f"POST /api/llm/test-stream failed ({resp.status_code}): {body}", file=sys.stderr)
                return 6
            event_name = None
            data_lines: list[str] = []
            saw_done = False
            for raw in resp.iter_lines():
                line = raw.rstrip("\r\n")
                if line == "":
                    if data_lines:
                        payload = json.loads("\n".join(data_lines))
                        if event_name == "delta":
                            print(payload.get("text", ""), end="", flush=True)
                        elif event_name == "done":
                            saw_done = True
                            usage_info = json.dumps(payload["usage"], ensure_ascii=False) if payload.get("usage") else "None"
                            print(
                                f"\n\n[DONE] model={payload.get('model')} "
                                f"request_id={payload.get('request_id')} "
                                f"upstream_request_id={payload.get('upstream_request_id')} "
                                f"usage={usage_info}"
                            )
                        elif event_name == "error":
                            print(f"\n[ERROR] {json.dumps(payload, ensure_ascii=False)}", file=sys.stderr)
                            return 7
                        event_name = None
                        data_lines = []
                    continue
                if line.startswith("event:"):
                    event_name = line[6:].strip()
                elif line.startswith("data:"):
                    data_lines.append(line[5:].strip())
            if not saw_done:
                print("\nStream ended without terminal done event (result_unknown).", file=sys.stderr)
                return 8
        usage_resp = client.get("/api/llm/usage", params={"limit": 3})
        if usage_resp.status_code == 200:
            print("Persisted usage summary:", json.dumps(usage_resp.json(), ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
