"""Public validation API used by the ``analyze_*.py`` scripts.

Scripts must depend on this facade (plus the layered public modules) instead of
reaching into private helpers of the legacy monolith, so a strategy change
cannot silently leave validation on an old implementation.
"""
from __future__ import annotations

from marksix import diagnostics as _diagnostics
from marksix import queries as _queries
from marksix import strategies as _strategies

draws_ordered_asc = _queries._draws_ordered_asc

normalize_scores = _strategies._normalize
frequency_map = _strategies._freq_map
omission_map = _strategies._omission_map
momentum_map = _strategies._momentum_map
pick_top_six = _strategies._pick_top_six
compute_feature_maps = _strategies._compute_feature_maps
weighted_score_map = _strategies._weighted_score_map
apply_weight_config = _strategies._apply_weight_config
softmax_weights = _strategies._softmax_weights
percentile_rank_map = _strategies._percentile_rank_map
rank_correlation = _strategies._rank_correlation
performance_logit = _strategies._performance_logit
coherence_weights = _strategies._adaptive_coherence_weights
combine_adaptive_weights = _strategies._combine_adaptive_weights
fusion_scores = _strategies.adaptive_fusion_scores
vote_score_by_rule = _strategies._vote_score_by_rule
VOTE_MEMBER_ORDER = tuple(_diagnostics._VOTE_MEMBER_ORDER)
vote_member_configs = _diagnostics._vote_member_configs
