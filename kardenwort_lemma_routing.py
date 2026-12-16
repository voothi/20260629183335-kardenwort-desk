"""Pure functional core helpers for lemma-batch chunking, routing, and failover decisions."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple


@dataclass
class ChunkAccumulator:
    """Mutable accumulator for merging chunked lemma fast-path translation batches."""

    active_provider: str
    chunk_prov: str
    visited: Set[str]
    translations: Dict[str, Any] = field(default_factory=dict)
    last_error: Any = None
    last_envelope: Optional[Dict[str, Any]] = None


def _parse_raw_providers(provider: Any) -> List[str]:
    return [p.strip().lower() for p in str(provider or "").split(",") if p.strip()]


def _merge_chain_tail(head: Sequence[str], chain: Sequence[str]) -> List[str]:
    seen = set(head)
    tail = [p for p in chain if p not in seen]
    return list(dict.fromkeys(list(head) + tail))


def resolve_lemma_candidates(provider: Any, chain: Sequence[str]) -> Tuple[List[str], str]:
    """Resolve ordered candidate providers and initial active provider for lemma fast-path."""
    raw_providers = _parse_raw_providers(provider)
    if not raw_providers or raw_providers == ["default"]:
        return list(chain), (chain[0] if chain else "google")
    if len(raw_providers) > 1:
        candidates = _merge_chain_tail(raw_providers, chain)
        return candidates, candidates[0]
    norm_p = raw_providers[0]
    if chain and norm_p == chain[0]:
        return list(chain), chain[0]
    return _merge_chain_tail([norm_p], chain), norm_p


def format_live_provenance(provider: Optional[str]) -> str:
    """Format canonical live provenance tag for a provider identifier."""
    return f"live:{provider}" if provider else "live:unknown"


def extract_live_provider_name(provenance: Any) -> Optional[str]:
    """Extract normalized provider name from a 'live:<provider>' provenance string."""
    text = str(provenance or "")
    if not text.startswith("live:"):
        return None
    name = text[5:].strip().lower()
    return name or None


def parse_check_ips(raw_ips: str) -> List[str]:
    """Parse comma-separated fast-connectivity probe IPs."""
    return [ip.strip() for ip in str(raw_ips or "").split(",") if ip.strip()]


def select_first_available_candidate(
    candidates: Sequence[str],
    excluded: Set[str],
    is_cooled_down_fn: Callable[[str], bool],
    allowed_set: Optional[Set[str]] = None,
) -> Optional[str]:
    """Return the first candidate not excluded, optionally in allowed_set, and not cooled down."""
    for cand in candidates:
        if cand in excluded:
            continue
        if allowed_set is not None and cand not in allowed_set:
            continue
        if not is_cooled_down_fn(cand):
            return cand
    return None


def resolve_cycle_recovery_provider(
    active_provider: str,
    candidates: Sequence[str],
    visited: Set[str],
    strategy: str,
    is_cooled_down_fn: Callable[[str], bool],
) -> Tuple[Optional[str], bool]:
    """Detect recursion cycle on active_provider and pick an unvisited chain fallback if any."""
    if active_provider not in visited:
        return active_provider, False
    if strategy != "chain":
        return None, True
    replacement = select_first_available_candidate(candidates, visited, is_cooled_down_fn)
    return replacement, True


def select_cooldown_replacement(
    active_provider: str,
    candidates: Sequence[str],
    visited: Set[str],
    strategy: str,
    is_cooled_down_fn: Callable[[str], bool],
) -> Optional[str]:
    """Return an unvisited non-cooled replacement when active_provider is in chain cooldown."""
    if strategy != "chain" or not is_cooled_down_fn(active_provider):
        return None
    return select_first_available_candidate(candidates, visited, is_cooled_down_fn)


def chunk_lemmas(lemmas: Sequence[str], batch_size: int) -> List[List[str]]:
    """Split lemmas into bounded chunks when batch_size > 0 and len(lemmas) > batch_size."""
    if batch_size > 0 and len(lemmas) > batch_size:
        return [list(lemmas[i : i + batch_size]) for i in range(0, len(lemmas), batch_size)]
    return [list(lemmas)]


def build_provider_order(
    active_provider: str,
    candidates: Sequence[str],
    visited: Set[str],
    strategy: str,
) -> List[str]:
    """Build ordered provider list for Tier 3 single-lemma resolution."""
    if strategy in ("strict", "offline_fallback"):
        return [active_provider]
    return [active_provider] + [p for p in candidates if p != active_provider and p not in visited]


def should_preempt_to_offline_argos(
    strategy: str,
    check_ips: Sequence[str],
    active_provider: str,
    offline_providers: Iterable[str],
) -> bool:
    """Return True when offline_fallback pre-check should probe connectivity for Argos."""
    offline_set = set(offline_providers)
    return (
        strategy == "offline_fallback"
        and bool(check_ips)
        and active_provider not in offline_set
        and "argos" in offline_set
    )


def should_probe_offline_fallback(
    strategy: str,
    active_provider: str,
    offline_providers: Iterable[str],
) -> bool:
    """Return True iff offline_fallback has an online active provider with an offline target."""
    offline_set = set(offline_providers)
    return (
        strategy == "offline_fallback"
        and bool(offline_set)
        and active_provider not in offline_set
    )


def has_remaining_offline_candidate(
    candidates: Sequence[str],
    excluded: Set[str],
    offline_providers: Iterable[str],
) -> bool:
    """Return True iff at least one non-excluded candidate is in offline_providers."""
    offline_set = set(offline_providers)
    for cand in candidates:
        if cand not in excluded and cand in offline_set:
            return True
    return False


def _chain_has_offline_target(
    candidates: Optional[Sequence[str]],
    excluded: Set[str],
    offline_set: Set[str],
) -> bool:
    if candidates is None:
        return True
    return has_remaining_offline_candidate(candidates, excluded, offline_set)


def should_probe_host_offline(
    strategy: str,
    active_provider: str,
    next_visited: Set[str],
    is_net_failure: bool,
    candidates: Optional[Sequence[str]] = None,
    offline_providers: Iterable[str] = ("argos",),
) -> bool:
    """Return True iff a tier exception warrants a blocking TCP host-offline probe."""
    offline_set = set(offline_providers)
    if not offline_set or active_provider in offline_set:
        return False
    if strategy == "offline_fallback":
        return bool(offline_set - next_visited)
    if strategy == "chain" and is_net_failure:
        return _chain_has_offline_target(candidates, next_visited | {active_provider}, offline_set)
    return False


def _select_offline_fallback(active_provider: str, next_visited: Set[str], host_offline: bool) -> Optional[str]:
    if active_provider != "argos" and "argos" not in next_visited and host_offline:
        return "argos"
    return None


def _select_chain_fallback(
    candidates: Sequence[str],
    excluded: Set[str],
    is_net_failure: bool,
    host_offline: bool,
    offline_providers: Iterable[str],
    is_cooled_down_fn: Callable[[str], bool],
) -> Optional[str]:
    if is_net_failure and host_offline:
        offline_hit = select_first_available_candidate(
            candidates, excluded, is_cooled_down_fn, allowed_set=set(offline_providers)
        )
        if offline_hit:
            return offline_hit
    return select_first_available_candidate(candidates, excluded, is_cooled_down_fn)


def select_tier_fallback_provider(
    strategy: str,
    active_provider: str,
    candidates: Sequence[str],
    next_visited: Set[str],
    is_net_failure: bool,
    host_offline: bool,
    offline_providers: Iterable[str],
    is_cooled_down_fn: Callable[[str], bool],
) -> Optional[str]:
    """Select next fallback provider after a batch-tier exception."""
    if strategy == "offline_fallback":
        return _select_offline_fallback(active_provider, next_visited, host_offline)
    if strategy != "chain":
        return None
    excluded = next_visited | {active_provider}
    return _select_chain_fallback(
        candidates, excluded, is_net_failure, host_offline, offline_providers, is_cooled_down_fn
    )


def _find_future_offline_index(
    provider_order: Sequence[str],
    start_idx: int,
    offline_set: Set[str],
) -> Optional[int]:
    for idx in range(start_idx, len(provider_order)):
        if provider_order[idx] in offline_set:
            return idx
    return None


def find_future_offline_candidate(
    providers: Sequence[str],
    start_idx: int,
    offline_providers: Iterable[str],
) -> Optional[int]:
    """Return the first index >= start_idx whose provider is in offline_providers, or None."""
    return _find_future_offline_index(providers, start_idx, set(offline_providers))


def should_probe_single_failover_offline(
    provider_order: Sequence[str],
    p_idx: int,
    candidate: str,
    strategy: str,
    is_net_failure: bool,
    offline_providers: Iterable[str],
) -> bool:
    """Return True iff Tier 3 single-lemma failover needs a host-offline TCP probe."""
    if strategy != "chain" or not is_net_failure:
        return False
    offline_set = set(offline_providers)
    if candidate in offline_set:
        return False
    return _find_future_offline_index(provider_order, p_idx + 1, offline_set) is not None


def _find_future_uncompleted_index(
    provider_order: Sequence[str],
    start_idx: int,
    is_cooled_down_fn: Callable[[str], bool],
) -> Optional[int]:
    for idx in range(start_idx, len(provider_order)):
        if not is_cooled_down_fn(provider_order[idx]):
            return idx
    return None


def find_next_single_provider_index(
    provider_order: Sequence[str],
    p_idx: int,
    strategy: str,
    is_net_failure: bool,
    host_offline: bool,
    offline_providers: Iterable[str],
    is_cooled_down_fn: Callable[[str], bool],
) -> Optional[int]:
    """Choose next candidate index in provider_order during Tier 3 single-lemma failover."""
    if strategy != "chain":
        return None
    if is_net_failure and host_offline:
        off_idx = _find_future_offline_index(provider_order, p_idx + 1, set(offline_providers))
        if off_idx is not None:
            return off_idx
    return _find_future_uncompleted_index(provider_order, p_idx + 1, is_cooled_down_fn)


def should_try_terminal_argos(
    strategy: str,
    active_provider: str,
    provider_order: Sequence[str],
    offline_providers: Iterable[str],
    check_ips: Sequence[str],
    host_offline: bool,
) -> bool:
    """Return True iff Tier 3 should perform a terminal offline Argos fallback."""
    offline_set = set(offline_providers)
    return (
        strategy == "offline_fallback"
        and active_provider not in offline_set
        and bool(check_ips)
        and host_offline
        and "argos" in offline_set
        and "argos" not in provider_order
    )


def parse_semicolon_batch(translated_text: str, expected_count: int) -> Optional[List[str]]:
    """Parse Tier 0 semicolon-joined (or newline fallback) batch output."""
    sc_parts = [p.strip() for p in translated_text.split(";") if p.strip()]
    if len(sc_parts) == expected_count:
        return sc_parts
    nl_parts = [p.strip() for p in translated_text.splitlines() if p.strip()]
    return nl_parts if len(nl_parts) == expected_count else None


def format_numbered_batch_input(lemmas: Sequence[str]) -> str:
    """Format Tier 1 numbered-prefix input payload."""
    return "\n".join(f"{idx + 1}. {lemma}" for idx, lemma in enumerate(lemmas))


def is_echo_batch(lemmas: Sequence[str], parts: Sequence[str], strip_both: bool = False) -> bool:
    """Return True if every translated slot echoes its source lemma verbatim."""
    if strip_both:
        return all(parts[i].strip() == lemmas[i].strip() for i in range(len(lemmas)))
    return all(parts[i] == lemmas[i] for i in range(len(lemmas)))


def parse_newline_batch(translated_text: str, lemmas: Sequence[str]) -> Optional[List[str]]:
    """Parse Tier 2 newline-joined batch output, rejecting misaligned or echoed responses."""
    parts = [p.strip() for p in translated_text.splitlines() if p.strip()]
    if len(parts) != len(lemmas):
        return None
    if is_echo_batch(lemmas, parts, strip_both=False):
        return None
    return parts


def extract_error_envelope(exc: Any) -> Optional[Dict[str, Any]]:
    """Extract non-empty structured error envelope dict from an exception or result."""
    raw_env = getattr(exc, "envelope", None)
    if isinstance(raw_env, dict) and raw_env:
        return raw_env
    return None


def has_structured_error_payload(exc: Any, translation_exc_type: type) -> bool:
    """Return True if exception is a TranslationException or carries a dict envelope."""
    return isinstance(exc, translation_exc_type) or isinstance(getattr(exc, "envelope", None), dict)


def _promote_chunk_provider(acc: ChunkAccumulator, chunk_result: Mapping[str, Any]) -> str:
    chunk_prov = getattr(chunk_result, "provenance", None)
    if not chunk_prov:
        return acc.chunk_prov
    acc.chunk_prov = chunk_prov
    cand_p = extract_live_provider_name(chunk_prov)
    if cand_p and cand_p != acc.active_provider:
        acc.visited.add(acc.active_provider)
        acc.active_provider = cand_p
    return chunk_prov


def merge_chunk_result(
    acc: ChunkAccumulator,
    chunk_result: Mapping[str, Any],
    wrap_value_fn: Callable[[str, str], Any],
) -> None:
    """Merge a single chunk result into ChunkAccumulator preserving provenance and errors."""
    if getattr(chunk_result, "error", None) is not None:
        acc.last_error = chunk_result.error
    env = extract_error_envelope(chunk_result)
    if env is not None:
        acc.last_envelope = env
    this_chunk_prov = _promote_chunk_provider(acc, chunk_result)
    for k_lem, v_tr in chunk_result.items():
        v_prov = getattr(v_tr, "provenance", None) or this_chunk_prov
        acc.translations[k_lem] = wrap_value_fn(str(v_tr), v_prov)


def select_tier3_error(translations: Mapping[str, Any], tier3_errors: Sequence[Any]) -> Any:
    """Return last Tier 3 error iff any translation remains blank and errors were recorded."""
    if not tier3_errors:
        return None
    if any(not str(val).strip() for val in translations.values()):
        return tier3_errors[-1]
    return None
