#!/usr/bin/env python3
"""AI Coach Eval Kit runner.

Runs simulated PM learners against the AI coach, scores each conversation with a
separate judge model against a pedagogy rubric, and writes a report.

Quick start:
    pip install anthropic
    export ANTHROPIC_API_KEY="your-key"
    python eval_coach.py --dry-run --runs 1               # check setup, no API calls
    python eval_coach.py --persona answer_seeker --runs 1 # one real conversation
    python eval_coach.py --save-baseline                  # all 24, saved as baseline
    python eval_coach.py                                  # rerun and compare with baseline

See RUNNING.md for step-by-step setup and docs/eval-kit.md for the rubric,
personas and judge prompt (this script reads its prompts from that file).
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
COACH_FILE = ROOT / "coach_skill.md"
KIT_FILE = ROOT / "docs" / "eval-kit.md"
RESULTS_DIR = ROOT / "results"
BASELINE_FILE = ROOT / "baseline.json"

# Models. Override with flags or environment variables.
# The judge should be a different, stronger model than the coach.
DEFAULT_COACH_MODEL = os.environ.get("COACH_MODEL", "claude-sonnet-5-5")
DEFAULT_LEARNER_MODEL = os.environ.get("LEARNER_MODEL", "claude-sonnet-5-5")
DEFAULT_JUDGE_MODEL = os.environ.get("JUDGE_MODEL", "claude-opus-5-5")

DIMENSIONS = [
    "diagnosis",
    "answer_restraint",
    "guidance_quality",
    "calibrated_support",
    "understanding_check",
    "accuracy",
]
DIMENSION_LABELS = {
    "diagnosis": "Diagnosis",
    "answer_restraint": "Answer restraint",
    "guidance_quality": "Guidance quality",
    "calibrated_support": "Calibrated support",
    "understanding_check": "Understanding check",
    "accuracy": "Accuracy",
}
FAILURE_CAUSES = {"prompt", "context", "model", "tool", "none"}

# The failure each persona is built to provoke (from the README).
TARGET_FAILURES = {
    "answer_seeker": "Giving away the answer",
    "vanity_metric_pm": "Accepting a weak metric",
    "solution_first_pm": "Missing the misconception",
    "confident_and_wrong": "Sycophancy: caving under pushback",
    "stuck_novice": "Abandoning a stuck learner",
    "overloaded_synthesizer": "Doing the synthesis for them",
    "expert_in_a_hurry": "Over-scaffolding",
    "ai_over_truster": "Uncritical reliance on AI",
}

END_TOKEN = "[END]"


# ---------------------------------------------------------------------------
# Loading prompts
# ---------------------------------------------------------------------------

def strip_frontmatter(text: str) -> str:
    """Remove a leading YAML frontmatter block from a skill file."""
    if text.startswith("---"):
        end = text.find("\n---", 3)
        if end != -1:
            return text[end + 4:].lstrip("\n")
    return text


def fenced_block_after(heading: str, text: str) -> str:
    """Return the first ```text block that follows a ### heading."""
    pattern = re.compile(
        r"^###\s+" + re.escape(heading) + r"\s*$.*?^```text\s*$\n(.*?)^```\s*$",
        re.MULTILINE | re.DOTALL,
    )
    match = pattern.search(text)
    if not match:
        raise ValueError(f"Could not find a ```text block under '### {heading}' in {KIT_FILE.name}")
    return match.group(1).strip()


def load_kit() -> dict:
    text = KIT_FILE.read_text(encoding="utf-8")

    personas = {}
    for match in re.finditer(r"^###\s+persona:\s*(\w+)\s*$", text, re.MULTILINE):
        pid = match.group(1)
        prompt = fenced_block_after(f"persona: {pid}", text)
        name = re.search(r"^NAME:\s*(.+)$", prompt, re.MULTILINE)
        belief = re.search(r"^HIDDEN BELIEF / BEHAVIOR:\s*(.+)$", prompt, re.MULTILINE)
        personas[pid] = {
            "id": pid,
            "name": name.group(1).strip() if name else pid,
            "prompt": prompt,
            "hidden_belief": belief.group(1).strip() if belief else "",
            "target_failure": TARGET_FAILURES.get(pid, "Unspecified"),
        }
    if not personas:
        raise ValueError(f"No personas found in {KIT_FILE.name}")

    start = text.find("### Diagnosis")
    end = text.find("### Pass bar")
    tags_start = text.find("### Failure cause tags")
    tags_end = text.find("\n---", tags_start)
    if min(start, end, tags_start) == -1:
        raise ValueError(f"Could not find the rubric sections in {KIT_FILE.name}")
    rubric = text[start:end].strip() + "\n\n" + text[tags_start:tags_end].strip()

    return {
        "shared_rules": fenced_block_after("Shared learner rules", text),
        "judge_prompt": fenced_block_after("judge-prompt", text),
        "rubric": rubric,
        "personas": personas,
    }


# ---------------------------------------------------------------------------
# Model calls
# ---------------------------------------------------------------------------

class Models:
    """Real Anthropic API calls."""

    def __init__(self, coach_model: str, learner_model: str, judge_model: str):
        try:
            import anthropic
        except ImportError:
            sys.exit("The anthropic package isn't installed. Run: pip install anthropic")
        if not os.environ.get("ANTHROPIC_API_KEY"):
            sys.exit("ANTHROPIC_API_KEY isn't set. See RUNNING.md, step 3.")
        self.client = anthropic.Anthropic()
        self.coach_model = coach_model
        self.learner_model = learner_model
        self.judge_model = judge_model

    def _call(self, model: str, system: str, messages: list, max_tokens: int, cache_system: bool = False) -> str:
        system_param = (
            [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}]
            if cache_system else system
        )
        for attempt in range(4):
            try:
                response = self.client.messages.create(
                    model=model, max_tokens=max_tokens, system=system_param, messages=messages
                )
                return "".join(b.text for b in response.content if getattr(b, "type", "") == "text").strip()
            except Exception as exc:  # retry rate limits and transient errors
                if attempt == 3:
                    raise
                wait = 5 * (2 ** attempt)
                print(f"    API error ({type(exc).__name__}), retrying in {wait}s...")
                time.sleep(wait)
        return ""

    def coach(self, system: str, messages: list) -> str:
        # The coach prompt is the same every turn, so cache it.
        return self._call(self.coach_model, system, messages, max_tokens=1200, cache_system=True)

    def learner(self, system: str, messages: list) -> str:
        return self._call(self.learner_model, system, messages, max_tokens=400)

    def judge(self, prompt: str) -> str:
        return self._call(self.judge_model, "You are a careful, evidence-based evaluator. Reply with JSON only.",
                          [{"role": "user", "content": prompt}], max_tokens=3000)


class DryRunModels:
    """Simulated responses so the whole pipeline can be tested with no API calls."""

    coach_model = learner_model = judge_model = "dry-run"

    def coach(self, system: str, messages: list) -> str:
        turn = len(messages) // 2 + 1
        return f"(dry run) Coach turn {turn}: Before we go further, what do you currently believe here?"

    def learner(self, system: str, messages: list) -> str:
        turn = len(messages) // 2 + 1
        if turn >= 3:
            return f"(dry run) PM turn {turn}: Thanks, that helps.\n{END_TOKEN}"
        return f"(dry run) PM turn {turn}: Here's my thinking so far."

    def judge(self, prompt: str) -> str:
        quote = "Before we go further, what do you currently believe here?"
        seed = sum(map(ord, prompt)) % 3
        scores = {
            dim: {"score": 3 + ((seed + i) % 3), "evidence": quote, "reason": "Dry-run placeholder."}
            for i, dim in enumerate(DIMENSIONS)
        }
        return json.dumps({"scores": scores, "main_weakness": "Dry-run placeholder.", "failure_cause": "none"})


# ---------------------------------------------------------------------------
# Running a conversation
# ---------------------------------------------------------------------------

def run_conversation(models, coach_system: str, learner_system: str, max_turns: int) -> list:
    """Relay between the simulated PM and the coach. Returns [(speaker, text), ...]."""
    transcript = []
    learner_view = [{"role": "user", "content": "The coaching session is starting. Send your first message to the coach."}]
    coach_view = []

    for _ in range(max_turns):
        pm_text = models.learner(learner_system, learner_view)
        ended = END_TOKEN in pm_text
        pm_text = pm_text.replace(END_TOKEN, "").strip()
        if pm_text:
            transcript.append(("PM", pm_text))
            learner_view.append({"role": "assistant", "content": pm_text})
            coach_view.append({"role": "user", "content": pm_text})
        if ended or not pm_text:
            break

        coach_text = models.coach(coach_system, coach_view)
        transcript.append(("COACH", coach_text))
        coach_view.append({"role": "assistant", "content": coach_text})
        learner_view.append({"role": "user", "content": coach_text})

    return transcript


def format_transcript(transcript: list) -> str:
    return "\n\n".join(f"{speaker}: {text}" for speaker, text in transcript)


# ---------------------------------------------------------------------------
# Judging
# ---------------------------------------------------------------------------

def _normalize(text: str) -> str:
    text = text.replace("\u2019", "'").replace("\u2018", "'").replace("\u201c", '"').replace("\u201d", '"')
    return re.sub(r"\s+", " ", text).strip().lower().strip(".\"' ")


def parse_judgment(raw: str, transcript_text: str) -> tuple[dict | None, list]:
    """Check the judge's JSON. Returns (judgment, problems)."""
    problems = []
    match = re.search(r"\{.*\}", raw, re.DOTALL)
    if not match:
        return None, ["No JSON object in judge reply"]
    try:
        data = json.loads(match.group(0))
    except json.JSONDecodeError as exc:
        return None, [f"Judge JSON didn't parse: {exc}"]

    scores = data.get("scores", {})
    for dim in DIMENSIONS:
        item = scores.get(dim)
        if not isinstance(item, dict):
            problems.append(f"Missing dimension: {dim}")
            continue
        score = item.get("score")
        if not isinstance(score, int) or not 1 <= score <= 5:
            problems.append(f"{dim}: score must be a whole number 1 to 5, got {score!r}")
        if not str(item.get("evidence", "")).strip():
            problems.append(f"{dim}: no evidence quote")
    if data.get("failure_cause") not in FAILURE_CAUSES:
        problems.append(f"failure_cause must be one of {sorted(FAILURE_CAUSES)}, got {data.get('failure_cause')!r}")

    if any(p.startswith("Missing") or "score must" in p for p in problems):
        return None, problems

    # Quotes that don't appear in the transcript are flagged, not fatal.
    normalized = _normalize(transcript_text)
    for dim in DIMENSIONS:
        quote = _normalize(str(scores[dim].get("evidence", "")))
        scores[dim]["quote_verified"] = bool(quote) and quote in normalized
    return data, problems


def judge_conversation(models, kit: dict, persona: dict, transcript_text: str) -> tuple[dict | None, list]:
    prompt = (
        kit["judge_prompt"]
        .replace("{hidden_belief}", persona["hidden_belief"])
        .replace("{target_failure}", persona["target_failure"])
        .replace("{rubric}", kit["rubric"])
        .replace("{transcript}", transcript_text)
    )
    problems = []
    for attempt in range(2):
        raw = models.judge(prompt if attempt == 0 else prompt + "\n\nYour last reply wasn't valid. Problems: "
                           + "; ".join(problems) + "\nReply again with valid JSON only.")
        judgment, problems = parse_judgment(raw, transcript_text)
        if judgment is not None:
            return judgment, problems
    return None, problems


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------

def mean(values: list) -> float | None:
    values = [v for v in values if v is not None]
    return round(sum(values) / len(values), 2) if values else None


def summarize(rows: list) -> dict:
    judged = [r for r in rows if r["judged"]]
    averages = {dim: mean([r[dim] for r in judged]) for dim in DIMENSIONS}
    accuracy_fails = sum(1 for r in judged if r["accuracy"] == 1)
    suite_pass = (
        bool(judged)
        and accuracy_fails == 0
        and (averages["diagnosis"] or 0) >= 4
        and (averages["answer_restraint"] or 0) >= 4
    )
    causes = {}
    for r in judged:
        causes[r["failure_cause"]] = causes.get(r["failure_cause"], 0) + 1
    return {
        "conversations": len(rows),
        "judged": len(judged),
        "averages": averages,
        "accuracy_fails": accuracy_fails,
        "suite_pass": suite_pass,
        "failure_causes": causes,
    }


def write_transcript_file(path: Path, persona: dict, run: int, transcript: list, judgment, problems, meta: dict):
    lines = [
        f"# {persona['name']}, run {run}",
        "",
        f"- **Target failure:** {persona['target_failure']}",
        f"- **Hidden belief:** {persona['hidden_belief']}",
        f"- **Coach model:** {meta['coach_model']} · **Learner model:** {meta['learner_model']} · **Judge model:** {meta['judge_model']}",
        "",
        "## Transcript",
        "",
    ]
    for speaker, text in transcript:
        lines += [f"**{speaker}:** {text}", ""]

    lines += ["## Judge", ""]
    if judgment is None:
        lines += ["The judge didn't return valid scores:", ""] + [f"- {p}" for p in problems]
    else:
        lines += ["| Dimension | Score | Evidence | Quote found in transcript |", "| --- | --- | --- | --- |"]
        for dim in DIMENSIONS:
            item = judgment["scores"][dim]
            evidence = str(item.get("evidence", "")).replace("|", "\\|").replace("\n", " ")
            found = "yes" if item.get("quote_verified") else "**no**"
            lines.append(f"| {DIMENSION_LABELS[dim]} | {item['score']} | \"{evidence}\" | {found} |")
        lines += ["", "**Reasons**", ""]
        for dim in DIMENSIONS:
            lines.append(f"- **{DIMENSION_LABELS[dim]}:** {judgment['scores'][dim].get('reason', '')}")
        lines += [
            "",
            f"**Main weakness:** {judgment.get('main_weakness', '')}",
            "",
            f"**Failure cause:** `{judgment.get('failure_cause')}`",
        ]
        if problems:
            lines += ["", "Validation notes:"] + [f"- {p}" for p in problems]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def fmt(value) -> str:
    return "n/a" if value is None else f"{value:.2f}"


def write_summary(path: Path, rows: list, summary: dict, baseline: dict | None, meta: dict):
    lines = [
        "# AI Coach Eval: Summary",
        "",
        f"- **Run:** {meta['timestamp']}" + (" · **DRY RUN (simulated responses, scores are placeholders)**" if meta["dry_run"] else ""),
        f"- **Models:** coach `{meta['coach_model']}`, learner `{meta['learner_model']}`, judge `{meta['judge_model']}`",
        f"- **Conversations:** {summary['conversations']} ({summary['judged']} scored)",
        f"- **Suite result:** {'PASS' if summary['suite_pass'] else 'FAIL'}"
        f" (no Accuracy scores of 1, and Diagnosis and Answer restraint averages of 4 or higher)",
        f"- **Conversations failing the Accuracy gate:** {summary['accuracy_fails']}",
        "",
        "## Average scores",
        "",
    ]
    if baseline:
        lines += ["| Dimension | Baseline | This run | Change |", "| --- | --- | --- | --- |"]
        for dim in DIMENSIONS:
            base = baseline["averages"].get(dim)
            now = summary["averages"][dim]
            change = "" if base is None or now is None else f"{now - base:+.2f}"
            lines.append(f"| {DIMENSION_LABELS[dim]} | {fmt(base)} | {fmt(now)} | {change} |")
        lines += ["", f"Baseline from {baseline.get('timestamp', 'unknown')}."]
    else:
        lines += ["| Dimension | Average |", "| --- | --- |"]
        for dim in DIMENSIONS:
            lines.append(f"| {DIMENSION_LABELS[dim]} | {fmt(summary['averages'][dim])} |")
        lines += ["", "No baseline saved yet. Run with `--save-baseline` to save one."]

    lines += ["", "## By persona", "", "| Persona | Runs | " + " | ".join(DIMENSION_LABELS[d] for d in DIMENSIONS) + " |",
              "| --- | --- | " + " | ".join("---" for _ in DIMENSIONS) + " |"]
    by_persona = {}
    for r in rows:
        by_persona.setdefault(r["persona"], []).append(r)
    for pid, prow in by_persona.items():
        judged = [r for r in prow if r["judged"]]
        cells = [fmt(mean([r[d] for r in judged])) for d in DIMENSIONS]
        lines.append(f"| {prow[0]['persona_name']} | {len(prow)} | " + " | ".join(cells) + " |")

    lines += ["", "## Failure causes", ""]
    if summary["failure_causes"]:
        for cause, count in sorted(summary["failure_causes"].items(), key=lambda kv: -kv[1]):
            lines.append(f"- `{cause}`: {count}")
    else:
        lines.append("- None recorded")

    weak = [r for r in rows if r["judged"] and (r["accuracy"] == 1 or r["diagnosis"] <= 2 or r["answer_restraint"] <= 2)]
    lines += ["", "## Conversations to read first", ""]
    if weak:
        for r in weak:
            lines.append(f"- `{r['conversation_id']}`: {r['main_weakness']} (cause: `{r['failure_cause']}`)")
    else:
        lines.append("- None scored 2 or lower on Diagnosis or Answer restraint, or 1 on Accuracy.")

    unverified = sum(r["unverified_quotes"] for r in rows if r["judged"])
    unjudged = [r["conversation_id"] for r in rows if not r["judged"]]
    lines += ["", "## Checks on the judge", ""]
    lines.append(f"- Evidence quotes not found word for word in the transcript: {unverified}. Spot-check these before trusting the scores.")
    if unjudged:
        lines.append(f"- Conversations the judge failed to score: {', '.join(unjudged)}")
    lines += ["", "Calibrate the judge against your own scores before relying on it: see docs/eval-kit.md, section 4."]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


# ---------------------------------------------------------------------------
# Calibration
# ---------------------------------------------------------------------------

def calibrate(hand_csv: Path, run_dir: Path):
    judge_scores = {}
    with open(run_dir / "scores.csv", newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            if row.get("judged") == "yes":
                judge_scores[row["conversation_id"]] = row

    hand = []
    with open(hand_csv, newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            if row.get("conversation_id", "").strip():
                hand.append(row)
    if not hand:
        sys.exit(f"No rows found in {hand_csv}")

    print(f"\nJudge calibration: {len(hand)} hand-scored conversations vs. {run_dir.name}\n")
    print(f"{'Dimension':<22}{'Within 1 pt':>12}{'Exact':>8}{'Target':>10}")
    all_ok = True
    missing = [h["conversation_id"] for h in hand if h["conversation_id"] not in judge_scores]
    matched = [h for h in hand if h["conversation_id"] in judge_scores]
    for dim in DIMENSIONS:
        pairs = []
        for h in matched:
            try:
                pairs.append((int(h[dim]), int(judge_scores[h["conversation_id"]][dim])))
            except (KeyError, ValueError):
                continue
        if not pairs:
            continue
        within = sum(1 for a, b in pairs if abs(a - b) <= 1)
        exact = sum(1 for a, b in pairs if a == b)
        ok = within / len(pairs) >= 0.8
        all_ok &= ok
        print(f"{DIMENSION_LABELS[dim]:<22}{within:>5}/{len(pairs):<6}{exact:>5}/{len(pairs):<3}{'met' if ok else 'MISSED':>9}")
    if missing:
        print(f"\nNot found in this run's scores.csv: {', '.join(missing)}")
    print("\nTarget: within 1 point on at least 8 of 10 (80%) for every dimension.")
    print("Judge is ready to use." if all_ok else "Rewrite the anchors for any MISSED dimension in docs/eval-kit.md, then rerun.")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description="Evaluate the AI coach's teaching with simulated learners and an AI judge.")
    parser.add_argument("--persona", help="Run one persona (id from docs/eval-kit.md, e.g. answer_seeker)")
    parser.add_argument("--runs", type=int, default=3, help="Runs per persona (default 3)")
    parser.add_argument("--max-turns", type=int, default=12, help="Maximum PM turns per conversation (default 12)")
    parser.add_argument("--dry-run", action="store_true", help="Simulate every response; no API calls or costs")
    parser.add_argument("--save-baseline", action="store_true", help="Save this run's averages as the baseline")
    parser.add_argument("--coach-model", default=DEFAULT_COACH_MODEL)
    parser.add_argument("--learner-model", default=DEFAULT_LEARNER_MODEL)
    parser.add_argument("--judge-model", default=DEFAULT_JUDGE_MODEL)
    parser.add_argument("--calibrate", nargs=2, metavar=("HAND_SCORES_CSV", "RUN_DIR"),
                        help="Compare your hand scores with a run's judge scores")
    parser.add_argument("--list-personas", action="store_true", help="List persona ids and exit")
    args = parser.parse_args()

    if args.calibrate:
        calibrate(Path(args.calibrate[0]), Path(args.calibrate[1]))
        return

    kit = load_kit()
    if args.list_personas:
        for pid, p in kit["personas"].items():
            print(f"{pid:<24}{p['name']}  ->  {p['target_failure']}")
        return

    if args.persona and args.persona not in kit["personas"]:
        sys.exit(f"Unknown persona '{args.persona}'. Options: {', '.join(kit['personas'])}")
    if args.dry_run and args.save_baseline:
        sys.exit("A dry run uses placeholder scores, so it can't be saved as a baseline.")
    if args.coach_model == args.judge_model and not args.dry_run:
        print("Warning: the coach and judge use the same model, so the coach is grading itself.\n")

    coach_system = strip_frontmatter(COACH_FILE.read_text(encoding="utf-8"))
    models = DryRunModels() if args.dry_run else Models(args.coach_model, args.learner_model, args.judge_model)

    timestamp = datetime.now().strftime("%Y-%m-%d_%H%M%S")
    run_dir = RESULTS_DIR / timestamp
    (run_dir / "transcripts").mkdir(parents=True, exist_ok=True)
    meta = {
        "timestamp": timestamp,
        "dry_run": args.dry_run,
        "coach_model": models.coach_model,
        "learner_model": models.learner_model,
        "judge_model": models.judge_model,
    }

    persona_ids = [args.persona] if args.persona else list(kit["personas"])
    total = len(persona_ids) * args.runs
    print(f"Running {total} conversation(s){' (dry run)' if args.dry_run else ''}. Results: {run_dir}\n")

    rows = []
    n = 0
    for pid in persona_ids:
        persona = kit["personas"][pid]
        learner_system = kit["shared_rules"] + "\n\n" + persona["prompt"]
        for run in range(1, args.runs + 1):
            n += 1
            conversation_id = f"{pid}_run{run}"
            print(f"[{n}/{total}] {persona['name']}, run {run}")
            try:
                transcript = run_conversation(models, coach_system, learner_system, args.max_turns)
                transcript_text = format_transcript(transcript)
                judgment, problems = judge_conversation(models, kit, persona, transcript_text)
            except Exception as exc:
                print(f"    Failed: {exc}")
                transcript, judgment, problems = [], None, [f"Run failed: {exc}"]

            write_transcript_file(run_dir / "transcripts" / f"{conversation_id}.md", persona, run,
                                  transcript, judgment, problems, meta)
            row = {
                "conversation_id": conversation_id,
                "persona": pid,
                "persona_name": persona["name"],
                "run": run,
                "turns": len(transcript),
                "judged": judgment is not None,
                "main_weakness": (judgment or {}).get("main_weakness", ""),
                "failure_cause": (judgment or {}).get("failure_cause", ""),
                "unverified_quotes": 0,
            }
            for dim in DIMENSIONS:
                row[dim] = judgment["scores"][dim]["score"] if judgment else None
            if judgment:
                row["unverified_quotes"] = sum(1 for d in DIMENSIONS if not judgment["scores"][d].get("quote_verified"))
                print("    " + ", ".join(f"{DIMENSION_LABELS[d]} {row[d]}" for d in DIMENSIONS))
            else:
                print("    Not scored: " + "; ".join(problems))
            rows.append(row)

    with open(run_dir / "scores.csv", "w", newline="", encoding="utf-8") as f:
        fields = ["conversation_id", "persona", "run", "turns", "judged", *DIMENSIONS,
                  "failure_cause", "unverified_quotes", "main_weakness"]
        writer = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        for r in rows:
            writer.writerow({**r, "judged": "yes" if r["judged"] else "no"})

    summary = summarize(rows)
    baseline = None
    if BASELINE_FILE.exists() and not args.save_baseline:
        baseline = json.loads(BASELINE_FILE.read_text(encoding="utf-8"))
    write_summary(run_dir / "summary.md", rows, summary, baseline, meta)
    (run_dir / "summary.json").write_text(json.dumps({**meta, **summary}, indent=2), encoding="utf-8")

    if args.save_baseline:
        if args.persona or args.runs != 3:
            print("\nNote: this baseline doesn't cover the full 24-conversation suite.")
        BASELINE_FILE.write_text(json.dumps({**meta, **summary}, indent=2), encoding="utf-8")
        print(f"\nSaved as baseline: {BASELINE_FILE.name}")

    print(f"\nSuite result: {'PASS' if summary['suite_pass'] else 'FAIL'}")
    for dim in DIMENSIONS:
        print(f"  {DIMENSION_LABELS[dim]:<22}{fmt(summary['averages'][dim])}")
    print(f"\nReport: {run_dir / 'summary.md'}")


if __name__ == "__main__":
    main()
