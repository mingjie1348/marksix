#!/usr/bin/env python3
"""Backward-compatible facade for the layered :mod:`marksix` package.

All historical names (public and private) stay importable from here and
attribute assignment is forwarded to the owning module, so tests and legacy
callers that patch ``marksix_local.<name>`` keep affecting the implementation.
"""
from __future__ import annotations

import sys
import types

import marksix_db
from marksix import cli, constants, diagnostics, domain, queries, services, sources, strategies

SUBMODULES = {
    "constants": constants,
    "domain": domain,
    "queries": queries,
    "sources": sources,
    "strategies": strategies,
    "diagnostics": diagnostics,
    "services": services,
    "cli": cli,
    "marksix_db": marksix_db,
}

# Per-module export lists (kept as compact strings to keep this file small).
_EXPORT_GROUPS = {
    "cli": """\
build_parser cmd_audit_issues cmd_backtest cmd_bayes cmd_bootstrap cmd_check cmd_freshness cmd_maintain cmd_mc cmd_mine cmd_predict cmd_review cmd_show cmd_sync cmd_verify_predictions cmd_watch main print_dashboard print_recommendation_sheet""",
    "constants": """\
ADAPTIVE_COHERENCE_BETA ADAPTIVE_ENSEMBLE_STRATEGY_ID ADAPTIVE_EXPERT_IDS ADAPTIVE_PERFORMANCE_DECAY ADAPTIVE_PERFORMANCE_MIN_REVIEWED ADAPTIVE_PERFORMANCE_WINDOW ADAPTIVE_PRIOR_STRENGTH ADAPTIVE_STRATEGY_ID ADAPTIVE_WEIGHT_FLOOR ALL_NUMBERS AVG_PICK_RANK_VAR BACKTEST_COMMIT_EVERY DB_PATH_DEFAULT ENSEMBLE_MEMBER_IDS FRESHNESS_CALENDAR_GRACE_DAYS FRESHNESS_MAX_CHECK_AGE_SECONDS FRESHNESS_MAX_DRAW_AGE_DAYS FRESHNESS_MODAL_NEXT_GAP_DAYS FRESHNESS_NEW_SEASON_DUE_DAY FRESHNESS_NEW_SEASON_DUE_MONTH FRESHNESS_STATE_KEYS FRESHNESS_YEAR_END_START GITHUB_DATASET_API_DEFAULT LOGGER LOTTERY_HK_URL_DEFAULT MARKSIX6_URL_DEFAULT MINED_CANDIDATE_VERSION MINED_CONFIG_KEY MINED_CONFIG_REBUILD_INTERVAL MINED_FOLDS MINED_MAX_OOS_GAIN_STD MINED_SELECTION_Z OFFICIAL_URL_DEFAULT PAIRED_EXACT_Z PICK_TOP_N_CANDIDATES RANK_VAR REFRESH_REQUIRED_KEY SCHEMA_VERSION SCORING_CONFIG_KEYS SCRIPT_DIR SPECIAL_PICK_REASON SPECIAL_REFERENCE_NOTE STRATEGY_IDS STRATEGY_LABELS THIRD_PARTY_MAX_PAGES_DEFAULT THIRD_PARTY_URLS_DEFAULT YEAR_END_ROLLOVER_DAY""",
    "diagnostics": """\
BAYES_DEFAULT_PRIOR_ALPHA BAYES_DEFAULT_PRIOR_SD BAYES_DEFAULT_RISK_AVERSION DEFAULT_JACKPOT_HKD DEFAULT_SEASON_DRAWS DEFAULT_TICKET_STAKE_HKD LEGACY_HIT_VARIANCE MC_CHUNK_SEASONS MC_DEFAULT_RUNS MC_DEFAULT_SEED NULL_HIT_VARIANCE PERIOD_STRATA POOL_BASELINE_HITS POOL_SIZES PRIZE3_BASELINE PRIZE_DIVIDENDS_HKD RANDOM_MAIN_HITS RANDOM_MAIN_RATE RANDOM_SPECIAL_RATE SIGNIFICANCE_Z_THRESHOLD VOTE_RULE_LABELS _VOTE_MEMBER_CONFIGS _VOTE_MEMBER_ORDER _dirichlet_multinomial_log_bf _exact_prize_moments _expert_history_desc _logistic _normal_one_sided_p _normal_two_sided_p _pool_null_moments _pool_tail_probability _prize_for_hits _replay_ticket_payouts _vote_member_configs bayes_decision_diagnostics bayes_strategy_shrinkage bayes_uniformity_diagnostics coherence_structure_diagnostics cold_rebound_diagnostics constraint_coverage_stats ensemble_integration_diagnostics hot_diagnostics mc_bankroll_diagnostics mc_null_diagnostics mc_pool_diagnostics meta_ensemble_diagnostics momentum_diagnostics print_bayes_decision_diagnostics print_bayes_strategy_shrinkage print_bayes_uniformity_diagnostics print_mc_bankroll_diagnostics print_mc_diagnostics print_mc_pool_diagnostics special_rate_diagnostics strategy_significance summary_stats vote_aggregation_diagnostics""",
    "domain": """\
DrawRecord _fmt_num _freshness_due_dates _parse_date build_issue display_issue issue_sort_key missing_issues_between missing_issues_since_latest next_issue parse_issue utc_now validate_draw_record""",
    "marksix_db": """\
DEFAULT_DB_PATH DuckDBAuditError DuckDBDatabase audit_legacy_tables database_exists""",
    "queries": """\
_column_exists _draws_ordered_asc _parse_state_time _table_exists assess_freshness connect_db get_database_status get_draw_issues_desc get_freshness_state get_latest_draw get_model_state get_pending_runs get_picks_for_run get_pool_numbers_for_run get_recent_reviews get_review_stats get_reviewed_runs_for_issue get_sync_state has_any_draw init_db load_draw_rows_before_issue load_recent_draws record_freshness_state record_sync_state set_model_state validate_database_records validate_schema_objects""",
    "services": """\
_prediction_snapshot _verify_review_fields audit_issue_continuity backfill_missing_special_picks generate_predictions prune_stale_pending_runs refresh_after_sync review_issue review_latest run_historical_backtest sync_from_records sync_latest_once upsert_draw""",
    "sources": """\
Request _extract_draw_date _extract_issue_no _extract_main_numbers _extract_special_number _lottolyzer_page_url _lottolyzer_total_pages _max_issue_key _parse_numbers _pick _to_int fetch_github_dataset_records fetch_latest_records_with_fallback fetch_lottery_hk_records fetch_lottolyzer_records fetch_marksix6_records fetch_official_records fetch_online_records_with_fallback fetch_online_records_with_multi_fallback fetch_records_from_url parse_draw_csv_text parse_github_dataset_csv parse_lottery_hk_html parse_lottolyzer_html parse_marksix6_json parse_official_json parse_url_list probe_data_sources urlopen""",
    "strategies": """\
ADAPTIVE_CONSENSUS_COEF ADAPTIVE_CONSENSUS_THRESHOLD ADAPTIVE_VARIANCE_COEF STRATEGY_SPECS StrategySpec _BASE_STRATEGY_CONFIGS _adaptive_coherence_weights _adaptive_performance_history _adaptive_performance_weights _adaptive_performance_weights_from_history _apply_weight_config _build_candidate_pools _candidate_mined_configs _combine_adaptive_weights _compute_feature_maps _config_signature _default_mined_config _duckdb_candidate_scores _ensemble_strategy _feature_records_for_mining _finalize_fold_scores _freq_map _mined_refit_boundary _momentum_map _normalize _odd_even_ok _omission_map _pair_affinity_map _percentile_rank_map _performance_logit _pick_top_six _pool_hit_count _python_candidate_scores _rank_correlation _rank_vote_score _satisfies_constraints _save_prediction_pools _select_mined_config _softmax_weights _vote_score_by_rule _weighted_score_map _zone_cold_map _zone_heat_map _zone_limit_ok adaptive_cold_start_report adaptive_fusion_scores adaptive_performance_status cached_mined_config effective_ensemble_member_ids ensure_mined_pattern_config generate_adaptive_strategy generate_strategy get_strategy_spec mine_pattern_config_from_rows mine_pattern_result mined_config_for_history mined_config_is_default mining_diagnostics strategy_display_label""",
}

_OWNERS = {
    name: SUBMODULES[module_name]
    for module_name, names in _EXPORT_GROUPS.items()
    for name in names.split()
}

# Populate the module dict eagerly so unittest.mock.patch sees local bindings
# (patches still forward to the owning module via _FacadeModule.__setattr__).
for _name, _owner in _OWNERS.items():
    globals()[_name] = getattr(_owner, _name)

__all__ = sorted(_OWNERS)


class _FacadeModule(types.ModuleType):
    """Forward attribute changes to the module that owns the symbol."""

    def __getattr__(self, name):
        owner = _OWNERS.get(name)
        if owner is None:
            raise AttributeError(name)
        return getattr(owner, name)

    def __setattr__(self, name, value):
        owner = _OWNERS.get(name)
        if owner is not None:
            setattr(owner, name, value)
        super().__setattr__(name, value)

    def __delattr__(self, name):
        # Only drop a facade binding; the owning module keeps its symbol.
        if name in self.__dict__:
            super().__delattr__(name)
        else:
            raise AttributeError(name)


_module = sys.modules[__name__]
_module.__class__ = _FacadeModule
for _sub_name, _sub_module in SUBMODULES.items():
    _module.__dict__[_sub_name] = _sub_module


def main() -> None:
    from marksix.cli import main as _main

    _main()


if __name__ == "__main__":
    main()
