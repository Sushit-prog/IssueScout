"""CLI for running evaluation of ranking methods."""

import argparse
import json
import logging
import sys
from pathlib import Path
from typing import Any

from issuescout.agent import run_agent
from issuescout.baselines.bm25 import BM25Index
from issuescout.eval.metrics import (
    RankingMetrics,
    compute_ranking_metrics,
    recall_at_k,
)
from issuescout.github.checkout import ensure_bare_repo, fetch_commit
from issuescout.llm import Budget, CostAbortError, LLMClient
from issuescout.tools.repo import list_files, read_files_batch

logger = logging.getLogger(__name__)

# The stop reasons an agent run can end with, in reporting order.
_STOP_REASONS = ("final_answer", "budget", "max_steps", "error")


def parse_args() -> argparse.Namespace:
    """Parse command line arguments."""
    parser = argparse.ArgumentParser(
        description="IssueScout evaluation runner",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "--data",
        type=Path,
        required=True,
        help="Path to evaluation data JSONL file",
    )
    parser.add_argument(
        "--method",
        type=str,
        required=True,
        choices=["bm25", "agent"],
        help="Ranking method to evaluate",
    )
    parser.add_argument(
        "--k",
        type=int,
        default=10,
        help="Number of top results to return per query",
    )
    parser.add_argument(
        "--out",
        type=Path,
        required=True,
        help="Output path for results JSON",
    )
    parser.add_argument(
        "--cache-dir",
        type=Path,
        default=Path(".cache/repos"),
        help="Directory for bare repository cache",
    )
    parser.add_argument(
        "--max-files",
        type=int,
        default=5000,
        help="Maximum files to index per repository",
    )
    parser.add_argument(
        "--origin-url",
        type=str,
        default=None,
        help=(
            "Custom origin URL for repository "
            "(e.g., file:///path/to/repo). Overrides default GitHub HTTPS URL."
        ),
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Enable verbose logging",
    )
    parser.add_argument(
        "--per-instance-budget-fraction",
        type=float,
        default=None,
        help=(
            "Optional per-instance budget slice as a fraction of the global "
            "budget (e.g., 0.1 means each instance gets 10% of the global cap). "
            "If set, a dedicated Budget is created per instance from the global "
            "limits. If omitted, a single shared Budget is used across all "
            "instances (default behavior)."
        ),
    )
    return parser.parse_args()


def load_eval_data(data_path: Path) -> list[dict[str, Any]]:
    """Load evaluation data from JSONL file.

    Each line should be a JSON object with:
    - owner: repository owner
    - repo: repository name
    - base_commit: commit SHA to evaluate at
    - issue_text: issue title + body text
    - gold_files: list of gold file paths (repo-relative)
    """
    data = []
    with data_path.open() as f:
        for line_num, line in enumerate(f, 1):
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
                data.append(obj)
            except json.JSONDecodeError as e:
                logger.error(f"Line {line_num}: Invalid JSON: {e}")
                raise
    return data


def get_bm25_results(
    bare_repo_path: Path,
    commit_sha: str,
    issue_text: str,
    k: int,
    max_files: int,
) -> list[tuple[str, float]]:
    """Run BM25 ranking on a repository at a specific commit.

    Args:
        bare_repo_path: Path to bare repository
        commit_sha: Commit SHA to evaluate at
        issue_text: Issue text to query with
        k: Number of top results
        max_files: Maximum files to index

    Returns:
        List of (file_path, score) tuples
    """
    # List source files at commit
    file_paths = list_files(
        bare_repo_path,
        commit_sha,
        max_files=max_files,
    )

    if not file_paths:
        logger.warning(f"No source files found at commit {commit_sha[:12]}")
        return []

    # Read file contents
    contents = read_files_batch(bare_repo_path, commit_sha, file_paths)

    # Build documents list
    documents = [(fp, contents[fp]) for fp in file_paths if fp in contents]

    if not documents:
        logger.warning(f"No readable files at commit {commit_sha[:12]}")
        return []

    # Build and query BM25 index
    index = BM25Index()
    index.build(documents)

    results = index.query(issue_text, k=k)
    return results


def build_agent_client() -> LLMClient:
    """Build a budget-enforced LLM client for the agent method from env config.

    Reads ISSUESCOUT_MODEL / LLM_MODEL and the run budget env vars. Raises
    ConfigError when no model is configured, which the caller surfaces as a
    per-instance error rather than crashing the whole run.
    """
    return LLMClient()


def build_slice_client(global_client: LLMClient, fraction: float) -> LLMClient:
    """Derive a per-instance client whose budget is ``fraction`` of the global one.

    The slice reuses the global client's model and completion_fn so it hits the
    same provider path, but carries a fresh, independently-capped Budget. This
    caps any single instance at ``fraction`` of the run's token/cost/call
    limits, so one instance cannot consume the whole budget and starve the
    others.
    """
    g = global_client.budget
    return LLMClient(
        model=global_client.model,
        budget=Budget(
            max_tokens=max(1, int(fraction * g.max_tokens)),
            max_cost_usd=fraction * g.max_cost_usd,
            max_calls=max(1, round(fraction * g.max_calls)),
        ),
        completion_fn=global_client.completion_fn,
        log_path=global_client.log_path,
    )


def get_agent_results(
    bare_repo_path: Path,
    commit_sha: str,
    issue_text: str,
    k: int,
    gold_files: list[str],
    client: LLMClient,
) -> tuple[RankingMetrics, list[str], dict[str, Any]]:
    """Run the agent localization loop and report recall before and after
    verification, plus per-task tool calls and LLM usage.

    The eval data carries a single ``issue_text`` blob (title + body), so it is
    passed as the issue body with an empty title.

    Returns:
        (post-verification metrics, post-verification predicted paths, extras)
        where extras holds pre/post recall, tool-call and usage breakdowns.
    """
    result = run_agent("", issue_text, bare_repo_path, commit_sha, client)

    gold = set(gold_files)
    pre_paths = [c.path for c in result.pre_verification_candidates]
    post_paths = [c.path for c in result.candidates]
    tool_calls = sum(len(s.tool_calls) for s in result.steps)

    metrics = compute_ranking_metrics(gold, post_paths)
    extras: dict[str, Any] = {
        "pre_verification_files": pre_paths,
        "recall_before_verification": recall_at_k(gold, pre_paths, k),
        "recall_after_verification": recall_at_k(gold, post_paths, k),
        "tool_calls": tool_calls,
        "usage": result.usage,
        "stop_reason": result.stop_reason,
        "dropped_citations": result.dropped_citations,
    }
    return metrics, post_paths, extras


def summarize_stop_reasons(
    stop_reasons: list[str],
    all_metrics: list[RankingMetrics],
) -> tuple[dict[str, int], float | None]:
    """Compute the stop-reason distribution and the final_answer-subset recall.

    ``stop_reasons`` and ``all_metrics`` are index-aligned (one entry per
    successful instance, in run order). Returns ``(distribution,
    subset_recall)`` where ``distribution`` counts each known stop reason and
    ``subset_recall`` is the mean Recall@5 over the instances that reached a
    ``final_answer`` only (``None`` when none did). Reporting the subset
    separately keeps budget-starved runs from hiding in the all-instance mean.
    """
    distribution = {reason: stop_reasons.count(reason) for reason in _STOP_REASONS}
    final_answer_recs = [
        all_metrics[idx].recall_at_5
        for idx, reason in enumerate(stop_reasons)
        if reason == "final_answer"
    ]
    subset_recall = sum(final_answer_recs) / len(final_answer_recs) if final_answer_recs else None
    return distribution, subset_recall


def evaluate_single(
    owner: str,
    repo: str,
    base_commit: str,
    issue_text: str,
    gold_files: list[str],
    cache_dir: Path,
    method: str,
    k: int,
    max_files: int,
    origin_url: str | None = None,
    client: LLMClient | None = None,
) -> tuple[RankingMetrics, list[str], dict[str, Any]]:
    """Evaluate a single issue-repo pair.

    Returns:
        Tuple of (RankingMetrics, predicted_file_list, extras). extras is empty
        for bm25 and holds agent before/after recall, tool-call and usage
        fields for the agent method.
    """
    # Ensure bare repo exists and fetch commit
    bare_repo_path = ensure_bare_repo(cache_dir, owner, repo, origin_url=origin_url)
    fetch_commit(bare_repo_path, base_commit)

    if method == "agent":
        return get_agent_results(
            bare_repo_path,
            base_commit,
            issue_text,
            k,
            gold_files,
            client or build_agent_client(),
        )

    # bm25
    results = get_bm25_results(bare_repo_path, base_commit, issue_text, k, max_files)
    predicted = [fp for fp, _ in results]
    metrics = compute_ranking_metrics(set(gold_files), predicted)
    return metrics, predicted, {}


def main() -> int:
    """Main entry point."""
    args = parse_args()

    # Configure logging
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    # Load evaluation data
    logger.info(f"Loading evaluation data from {args.data}")
    eval_data = load_eval_data(args.data)
    logger.info(f"Loaded {len(eval_data)} evaluation instances")

    # Run evaluation
    all_metrics: list[RankingMetrics] = []
    all_predictions: list[dict[str, Any]] = []
    # Agent stop reasons per instance (final_answer / budget / max_steps /
    # error), tracked so the distribution can be reported separately from the
    # all-instance average. Empty for the bm25 method.
    stop_reasons: list[str] = []

    # Agent method: one shared, budget-enforced client for the whole run so
    # the per-run token/cost caps hold across instances.
    agent_client: LLMClient | None = None
    if args.method == "agent":
        agent_client = build_agent_client()
        fr = args.per_instance_budget_fraction
        if fr is not None and not (0.0 < fr <= 1.0):
            logger.error("--per-instance-budget-fraction must be in (0, 1]")
            return 2
        if fr is not None:
            logger.info(
                f"Per-instance budget slice enabled: each instance is capped at "
                f"{fr:.2f} of the global budget (in addition to the shared cap)."
            )

    for i, item in enumerate(eval_data, 1):
        owner: str = item["owner"]
        repo: str = item["repo"]
        base_commit: str = item["base_commit"]
        issue_text: str = item["issue_text"]
        gold_files: list[str] = item["gold_files"]
        # Allow per-instance origin_url override from data file
        origin_url: str | None = item.get("origin_url", args.origin_url)

        logger.info(f"[{i}/{len(eval_data)}] Evaluating {owner}/{repo}@{base_commit[:12]}")

        # Per-instance budget slice: when enabled, derive a fresh client whose
        # budget is capped at the configured fraction of the global budget, so
        # a single instance cannot consume the whole run and starve the rest.
        slice_fraction = args.per_instance_budget_fraction
        inst_client: LLMClient | None
        if args.method == "agent" and agent_client is not None and slice_fraction is not None:
            inst_client = build_slice_client(agent_client, slice_fraction)
        else:
            inst_client = agent_client

        try:
            metrics, predicted, extras = evaluate_single(
                owner=owner,
                repo=repo,
                base_commit=base_commit,
                issue_text=issue_text,
                gold_files=gold_files,
                cache_dir=args.cache_dir,
                method=args.method,
                k=args.k,
                max_files=args.max_files,
                origin_url=origin_url,
                client=inst_client,
            )
            all_metrics.append(metrics)
            per_instance: dict[str, Any] = {
                "owner": owner,
                "repo": repo,
                "base_commit": base_commit,
                "gold_files": gold_files,
                "predicted_files": predicted,
                "metrics": metrics.to_dict(),
            }
            if extras:
                per_instance["agent"] = extras
                stop_reasons.append(extras["stop_reason"])
            all_predictions.append(per_instance)
            logger.info(
                f"  Recall@1: {metrics.recall_at_1:.3f}, "
                f"Recall@5: {metrics.recall_at_5:.3f}, "
                f"Recall@10: {metrics.recall_at_10:.3f}, "
                f"MRR: {metrics.mrr:.3f}"
            )
            if extras:
                logger.info(
                    f"  Recall@{args.k} before verification: "
                    f"{extras['recall_before_verification']:.3f}, "
                    f"after: {extras['recall_after_verification']:.3f}, "
                    f"tool calls: {extras['tool_calls']}, "
                    f"tokens: {extras['usage'].get('tokens_used')}, "
                    f"cost: {extras['usage'].get('cost_usd')}"
                )
        except CostAbortError as e:
            # A paid response with zero-cost enforcement on means we must stop
            # the whole run, not just this instance — spending money is the
            # failure we are guarding against.
            logger.error(f"  Cost abort: {e}; stopping the run.")
            all_predictions.append(
                {
                    "owner": owner,
                    "repo": repo,
                    "base_commit": base_commit,
                    "gold_files": gold_files,
                    "predicted_files": [],
                    "metrics": None,
                    "error": f"CostAbortError: {e}",
                }
            )
            break
        except Exception as e:
            logger.error(f"  Failed: {e}")
            all_predictions.append(
                {
                    "owner": owner,
                    "repo": repo,
                    "base_commit": base_commit,
                    "gold_files": gold_files,
                    "predicted_files": [],
                    "metrics": None,
                    "error": str(e),
                }
            )

    # Aggregate metrics (excluding failed)
    successful = [m for m in all_metrics if m is not None]
    if successful:
        from issuescout.eval.metrics import aggregate_metrics

        agg = aggregate_metrics(successful)
        logger.info("=== AGGREGATE METRICS ===")
        logger.info(f"Recall@1:  {agg.recall_at_1:.3f}")
        logger.info(f"Recall@5:  {agg.recall_at_5:.3f}")
        logger.info(f"Recall@10: {agg.recall_at_10:.3f}")
        logger.info(f"Precision@1:  {agg.precision_at_1:.3f}")
        logger.info(f"Precision@5:  {agg.precision_at_5:.3f}")
        logger.info(f"Precision@10: {agg.precision_at_10:.3f}")
        logger.info(f"MRR:       {agg.mrr:.3f}")
        logger.info(f"MAP@10:    {agg.map_at_10:.3f}")

    # Agent stop-reason reporting. Budget-starved runs must not hide in the
    # all-instance average, so the distribution is printed alongside a
    # final_answer-only recall figure.
    stop_reason_dist: dict[str, int] = {}
    final_answer_recall: float | None = None
    if args.method == "agent" and stop_reasons:
        stop_reason_dist, final_answer_recall = summarize_stop_reasons(stop_reasons, all_metrics)
        logger.info("=== AGENT STOP-REASON DISTRIBUTION ===")
        for reason in _STOP_REASONS:
            logger.info(f"{reason}: {stop_reason_dist.get(reason, 0)}")
        if final_answer_recall is not None:
            fa_count = stop_reasons.count("final_answer")
            logger.info(
                f"Recall@5 (final_answer subset only): "
                f"{final_answer_recall:.3f} ({fa_count} instances)"
            )
        else:
            logger.info("No instances reached a final answer; no final_answer subset to report.")

    # Write results
    output = {
        "method": args.method,
        "k": args.k,
        "total_instances": len(eval_data),
        "successful_instances": len(successful),
        "aggregate_metrics": agg.to_dict() if successful else None,
        "per_instance": all_predictions,
    }
    if args.method == "agent" and stop_reasons:
        output["stop_reason_distribution"] = stop_reason_dist
        output["final_answer_subset_recall_at_5"] = final_answer_recall

    args.out.parent.mkdir(parents=True, exist_ok=True)
    with args.out.open("w") as f:
        json.dump(output, f, indent=2)

    logger.info(f"Results written to {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
