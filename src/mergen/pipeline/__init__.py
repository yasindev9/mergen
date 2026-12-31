"""Pipeline orchestration services with lazy PEP 562 exports for fast CLI startup."""

from __future__ import annotations

from importlib import import_module
from typing import Any

_EXPORTS: dict[str, tuple[str, str]] = {
    "AdapterHealthInfo": ("mergen.pipeline.analyze_service", "AdapterHealthInfo"),
    "AnalyzeReport": ("mergen.pipeline.analyze_service", "AnalyzeReport"),
    "FundReadiness": ("mergen.pipeline.analyze_service", "FundReadiness"),
    "inspect_fund_readiness": ("mergen.pipeline.analyze_service", "inspect_fund_readiness"),
    "report_to_dict": ("mergen.pipeline.analyze_service", "report_to_dict"),
    "run_analyze": ("mergen.pipeline.analyze_service", "run_analyze"),
    "run_compare": ("mergen.pipeline.compare_service", "run_compare"),
    "run_compare_many": ("mergen.pipeline.compare_service", "run_compare_many"),
    "DemoSummary": ("mergen.pipeline.demo_service", "DemoSummary"),
    "build_demo_workspace": ("mergen.pipeline.demo_service", "build_demo_workspace"),
    "FileDropItemResult": ("mergen.pipeline.file_drop_service", "FileDropItemResult"),
    "FileDropSummary": ("mergen.pipeline.file_drop_service", "FileDropSummary"),
    "import_file_drop": ("mergen.pipeline.file_drop_service", "import_file_drop"),
    "MarketRow": ("mergen.pipeline.market_service", "MarketRow"),
    "MarketSnapshot": ("mergen.pipeline.market_service", "MarketSnapshot"),
    "get_market_snapshot": ("mergen.pipeline.market_service", "get_market_snapshot"),
    "ParseSummary": ("mergen.pipeline.parse_service", "ParseSummary"),
    "run_parse": ("mergen.pipeline.parse_service", "run_parse"),
    "AliasItem": ("mergen.pipeline.review_service", "AliasItem"),
    "ReviewItem": ("mergen.pipeline.review_service", "ReviewItem"),
    "add_manual_alias": ("mergen.pipeline.review_service", "add_manual_alias"),
    "decide_review": ("mergen.pipeline.review_service", "decide_review"),
    "list_aliases": ("mergen.pipeline.review_service", "list_aliases"),
    "list_reviews": ("mergen.pipeline.review_service", "list_reviews"),
    "scan_review_candidates": ("mergen.pipeline.review_service", "scan_review_candidates"),
    "unmerge_alias": ("mergen.pipeline.review_service", "unmerge_alias"),
    "AdapterSyncResult": ("mergen.pipeline.sync_service", "AdapterSyncResult"),
    "SyncSummary": ("mergen.pipeline.sync_service", "SyncSummary"),
    "get_fund_smart_since": ("mergen.pipeline.sync_service", "get_fund_smart_since"),
    "parse_since_arg": ("mergen.pipeline.sync_service", "parse_since_arg"),
    "run_sync": ("mergen.pipeline.sync_service", "run_sync"),
    "run_sync_all_existing": ("mergen.pipeline.sync_service", "run_sync_all_existing"),
    "validate_fund_code": ("mergen.pipeline.sync_service", "validate_fund_code"),
    "ClearFundSummary": ("mergen.pipeline.workspace_service", "ClearFundSummary"),
    "ClearSummary": ("mergen.pipeline.workspace_service", "ClearSummary"),
    "FundOverview": ("mergen.pipeline.workspace_service", "FundOverview"),
    "clear_fund": ("mergen.pipeline.workspace_service", "clear_fund"),
    "clear_workspace": ("mergen.pipeline.workspace_service", "clear_workspace"),
    "list_funds": ("mergen.pipeline.workspace_service", "list_funds"),
}

__all__ = sorted(_EXPORTS.keys())


def __getattr__(name: str) -> Any:
    target = _EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attr_name = target
    value = getattr(import_module(module_name), attr_name)
    globals()[name] = value
    return value
