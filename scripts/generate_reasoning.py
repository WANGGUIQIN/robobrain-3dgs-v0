#!/usr/bin/env python3
"""Generate R1-style reasoning traces for existing plan.json files.

Uses a vision-capable chat model (default: gpt-5-mini via yunwu.ai proxy) to
produce a reasoning chain for each episode covering:
  1) Scene analysis — objects, spatial relations, physical properties
  2) Strategy — task decomposition rationale, ordering choices
  3) Affordance reasoning — why each interaction region was chosen

The reasoning is saved as a "reasoning" field inside the existing plan.json.

Usage:
    export OPENAI_API_KEY=sk-...
    export OPENAI_BASE_URL=https://yunwu.ai/v1
    export REASONING_MODEL=gpt-5-mini

    # Dry run (1 episode, print result, no save)
    python scripts/generate_reasoning.py --dataset bridge --end 1 --dry_run

    # Resume across all datasets
    python scripts/generate_reasoning.py --all --resume --workers 8
"""

import argparse
import base64
import json
import os
import random
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from openai import OpenAI, RateLimitError

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

API_KEY = os.environ.get("OPENAI_API_KEY")
if not API_KEY:
    raise RuntimeError(
        "OPENAI_API_KEY environment variable is not set. "
        "Export it before running: export OPENAI_API_KEY=sk-..."
    )
BASE_URL = os.environ.get("OPENAI_BASE_URL", "https://yunwu.ai/v1")
MODEL = os.environ.get("REASONING_MODEL", "gpt-5-mini")
DATA_ROOT = Path(__file__).parent.parent / "data" / "processed"

# ---------------------------------------------------------------------------
# Prompt
# ---------------------------------------------------------------------------

SYSTEM_PROMPT = """\
You are an expert robotics analyst. Given a scene image, a manipulation task, \
and an existing plan, produce TWO outputs as a single JSON object.

FIELD 1 — "reasoning" (string, <200 words, English):
A reasoning chain a robot planner would think through BEFORE outputting the plan, \
covering three sections in order:
  (1) SCENE ANALYSIS — name task-relevant objects, describe spatial relations, \
note physical properties (fragile, articulated, liquid-containing, transparent, \
deformable, etc.).
  (2) STRATEGY — which objects to manipulate and in what order; justify the \
ordering (or note when order is interchangeable); flag failure modes (collision, \
instability, occlusion).
  (3) AFFORDANCE REASONING — for each step, why the chosen interaction region \
suits the action (grip stability, force application, clearance).

FIELD 2 — "goal" (list of predicate objects):
The set of predicates that define task completion. The task is done when ALL \
predicates in this list are simultaneously true — order-invariant across the \
execution trajectory. Each predicate is a dict {"pred": <name>, "args": [<arg1>, \
<arg2>, ...]} using ONLY this vocabulary:

  contact:    holding(obj), released(obj), surface_contact(obj1, obj2), \
inserted(obj1, container)
  spatial:    on(obj, surface), above(obj1, obj2, gap), inside(obj1, container), \
aligned_xy(obj1, obj2, tol), distance(obj1, obj2, op, val), stacked_height(obj_set, op, val)
  pose:       stable(obj), upright(obj), level(obj), closed(obj), open(obj)
  safety:     support_stable(obj)

Guidelines for goal predicates:
  - Be MINIMAL: only the predicates that *must* hold to call the task done. \
Omit transient or per-step conditions.
  - When multiple objects are interchangeable (e.g., "stack three identical \
bowls"), express goal symmetrically — use stacked_height({obj1, obj2, obj3}, >=, 3) \
or the set of "on(...)" predicates that any valid permutation must satisfy.
  - Use string args for object names, numeric for thresholds, "<"/">"/">="/"<=" for op.

OUTPUT FORMAT: a SINGLE JSON object, no markdown, no code fences, no preamble:
{"reasoning": "...", "goal": [{"pred": "...", "args": [...]}, ...]}"""

USER_TEMPLATE = """\
Task: "{task}"

Existing plan summary:
{plan_summary}

Now write the reasoning chain for this manipulation task based on the image."""


def encode_image(path: str) -> str:
    with open(path, "rb") as f:
        return base64.b64encode(f.read()).decode()


def plan_to_summary(plan: dict) -> str:
    """Convert plan.json to a compact text summary for the prompt."""
    lines = []
    scene = plan.get("scene_objects", [])
    if scene:
        lines.append(f"Scene objects: {', '.join(scene)}")
    for s in plan.get("steps", []):
        step_num = s.get("step", "?")
        action = s.get("action", "?")
        target = s.get("target", "?")
        dest = s.get("destination", "")
        hint = s.get("affordance_hint", "") or target
        dest_str = f" -> {dest}" if dest else ""
        lines.append(f"  Step {step_num}: {action}({target}{dest_str}), region: {hint}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Core
# ---------------------------------------------------------------------------

def _extract_json(text: str) -> dict | None:
    """Best-effort: strip markdown fences, locate the first JSON object."""
    import re as _re
    m = _re.search(r"```(?:json)?\s*\n?(.*?)\n?```", text, _re.DOTALL)
    if m:
        text = m.group(1)
    m = _re.search(r"\{.*\}", text, _re.DOTALL)
    if not m:
        return None
    try:
        return json.loads(m.group(0))
    except json.JSONDecodeError:
        return None


def generate_reasoning(
    client: OpenAI, image_path: str, task: str, plan: dict,
    retries: int = 2, rl_retries: int = 8,
) -> dict | None:
    """Call the chat model, return {"reasoning": str, "goal": list}.

    Returns None on hard failure. If the model produces parseable JSON,
    both fields are returned; if JSON parsing fails but text is non-empty,
    return {"reasoning": text, "goal": []} so we don't lose the reasoning.
    """
    img_b64 = encode_image(image_path)
    summary = plan_to_summary(plan)
    user_text = USER_TEMPLATE.format(task=task, plan_summary=summary)

    messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {
            "role": "user",
            "content": [
                {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{img_b64}"}},
                {"type": "text", "text": user_text},
            ],
        },
    ]

    # Track logical retries (for bugs/empty output) separately from
    # rate-limit retries (yunwu throttling is expected and shouldn't burn
    # the small error budget). Each kind has its own counter and backoff.
    attempt = 0
    rl_attempts = 0
    while True:
        try:
            resp = client.chat.completions.create(
                model=MODEL,
                messages=messages,
                # max_tokens must cover BOTH the reasoning_tokens budget AND
                # the visible output for gpt-5/o-series reasoning models.
                # Empirically gpt-5-mini uses ~512 tokens just for reasoning,
                # so 2048 leaves ~1500 for the actual JSON answer.
                max_tokens=2048,
                temperature=0.4,
            )
            text = (resp.choices[0].message.content or "").strip()
            if len(text) < 30:
                if attempt < retries:
                    attempt += 1
                    time.sleep(1)
                    continue
                print(
                    f"    EMPTY ({image_path}): finish={resp.choices[0].finish_reason}, "
                    f"usage={resp.usage}",
                    flush=True,
                )
                return None

            obj = _extract_json(text)
            if obj is None or not isinstance(obj, dict) or "reasoning" not in obj:
                # JSON parse failed — preserve reasoning as raw text, empty goal.
                return {"reasoning": text, "goal": []}

            reasoning = str(obj.get("reasoning", "")).strip()
            goal = obj.get("goal", [])
            if not isinstance(goal, list):
                goal = []
            # Defensive: coerce each goal predicate to expected shape
            clean_goal = []
            for g in goal:
                if isinstance(g, dict) and "pred" in g:
                    clean_goal.append({
                        "pred": str(g["pred"]),
                        "args": list(g.get("args", [])),
                    })
            return {"reasoning": reasoning, "goal": clean_goal}

        except RateLimitError:
            # Exponential backoff with jitter: 5, 10, 20, 40, 80, 120, 120, 120 s.
            if rl_attempts < rl_retries:
                wait = min(120, 5 * (2 ** rl_attempts)) + random.uniform(0, 3)
                rl_attempts += 1
                time.sleep(wait)
                continue
            print(f"    RATE_LIMIT_EXHAUSTED ({image_path})", flush=True)
            return None
        except Exception as e:
            if attempt < retries:
                attempt += 1
                time.sleep(2 ** attempt)
                continue
            print(f"    ERROR ({image_path}): {e}", flush=True)
            return None


def process_episode(
    client: OpenAI, ep_dir: Path, dry_run: bool = False
) -> tuple[str, bool]:
    """Add reasoning and goal predicates to plan.json for one episode."""
    plan_path = ep_dir / "plan.json"
    image_path = ep_dir / "rgb_0.png"

    if not plan_path.exists() or not image_path.exists():
        return (ep_dir.name, False)

    plan = json.loads(plan_path.read_text())
    task = plan.get("task", "manipulation")

    result = generate_reasoning(client, str(image_path), task, plan)
    if result is None:
        return (ep_dir.name, False)

    reasoning = result.get("reasoning", "")
    goal = result.get("goal", [])

    if dry_run:
        print(f"\n{'='*60}")
        print(f"Episode: {ep_dir}")
        print(f"Task: {task}")
        print(f"\nReasoning ({len(reasoning.split())} words):")
        print(reasoning)
        print(f"\nGoal ({len(goal)} predicates):")
        for g in goal:
            print(f"  - {g['pred']}({', '.join(str(a) for a in g['args'])})")
        print(f"{'='*60}")
        return (ep_dir.name, True)

    plan["reasoning"] = reasoning
    plan["goal"] = goal
    plan_path.write_text(json.dumps(plan, indent=2, ensure_ascii=False))
    return (ep_dir.name, True)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def collect_episodes(args) -> list[Path]:
    """Gather episode directories based on CLI args."""
    if args.all:
        datasets = sorted(d for d in DATA_ROOT.iterdir() if d.is_dir())
    else:
        ds_dir = DATA_ROOT / args.dataset
        if not ds_dir.exists():
            print(f"ERROR: {ds_dir} not found")
            sys.exit(1)
        datasets = [ds_dir]

    episodes = []
    for ds_dir in datasets:
        eps = sorted(
            e for e in ds_dir.iterdir()
            if e.is_dir() and e.name.startswith("episode_") and (e / "plan.json").exists()
        )
        episodes.extend(eps)

    if args.end > 0:
        episodes = episodes[args.start:args.end]
    elif args.start > 0:
        episodes = episodes[args.start:]

    if args.resume:
        def _needs_annotation(ep: Path) -> bool:
            try:
                plan = json.loads((ep / "plan.json").read_text())
                # An episode is annotated only if BOTH fields exist & are non-empty
                has_reasoning = bool(plan.get("reasoning"))
                has_goal = bool(plan.get("goal"))
                return not (has_reasoning and has_goal)
            except Exception:
                return False
        episodes = [ep for ep in episodes if _needs_annotation(ep)]

    return episodes


def main():
    global MODEL
    parser = argparse.ArgumentParser(description="Generate R1-style reasoning for plan.json")
    parser.add_argument("--dataset", default="rlbench", help="Dataset under data/processed/")
    parser.add_argument("--all", action="store_true", help="Process all datasets")
    parser.add_argument("--start", type=int, default=0)
    parser.add_argument("--end", type=int, default=-1)
    parser.add_argument("--resume", action="store_true", help="Skip episodes with existing reasoning")
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--model", type=str, default=None)
    parser.add_argument("--dry_run", action="store_true", help="Process 1 episode, print, don't save")
    args = parser.parse_args()

    if args.model:
        MODEL = args.model

    episodes = collect_episodes(args)
    print(f"Episodes to process: {len(episodes)}")
    print(f"Model: {MODEL}")
    print(f"Base URL: {BASE_URL}")
    print(f"Workers: {args.workers}")
    print()

    if not episodes:
        print("Nothing to do.")
        return

    client = OpenAI(api_key=API_KEY, base_url=BASE_URL)

    if args.dry_run:
        process_episode(client, episodes[0], dry_run=True)
        return

    success = 0
    failed = 0
    t0 = time.time()

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = {pool.submit(process_episode, client, ep): ep for ep in episodes}

        for i, future in enumerate(as_completed(futures), 1):
            ep_id, ok = future.result()
            if ok:
                success += 1
            else:
                failed += 1
                print(f"  FAILED: {ep_id}", flush=True)

            if i % 50 == 0 or i == len(episodes):
                elapsed = time.time() - t0
                rate = i / elapsed if elapsed > 0 else 0
                eta = (len(episodes) - i) / rate if rate > 0 else 0
                print(
                    f"  [{i}/{len(episodes)}] "
                    f"ok={success} fail={failed} "
                    f"rate={rate:.2f}/s "
                    f"ETA={eta/60:.0f}min",
                    flush=True,
                )

    elapsed = time.time() - t0
    print(f"\nDone: {success} success, {failed} failed, {elapsed:.0f}s total")


if __name__ == "__main__":
    main()
