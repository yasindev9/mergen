"""Workspace paths, default config.toml, and local .env loader."""

# Author: Yasin Durak | https://github.com/yasindev9/mergen

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from pathlib import Path

WORKSPACE_ENV_VAR = "MERGEN_WORKSPACE"

DEFAULT_CONFIG_TOML = """\
# mergen yerel çalışma alanı yapılandırması (gizli anahtar yazmayın!)
# Gizli anahtarlar (ör. TCMB_EVDS_API_KEY) proje kökündeki .env dosyasında tutulur.

[workspace]
default_fund = ""
default_since = "2026-06-01"
log_level = "INFO"

[ui]
language = "en"

[adapters]
enabled = ["tr_tefas", "tr_evds", "tr_spk", "tr_kap", "tr_kap_oda", "tr_tcmb_ppk"]

[adapters.rate_limits]
# Saniyede azami istek (sunuculara nazik erişim)
tr_tefas = 0.5
tr_evds = 1.0
tr_spk = 0.5
tr_kap = 0.5
tr_kap_oda = 0.5
tr_tcmb_ppk = 0.5

[analysis]
# TEFAS fiyat serisi BIST kapanışını +1 iş günü gecikmeli yansıtır
default_benchmark_lag = 1
equity_fund_min_weight_pct = 40.0
rolling_beta_window_days = 60
zscore_mad_threshold = 2.5
event_window_days = 5
ml_min_days = 40
ml_contamination = 0.05
ml_random_state = 42

[matching]
auto_merge_threshold = 0.94
review_threshold = 0.78

[errors]
max_reject_ratio = 0.15
"""


@dataclass(frozen=True)
class WorkspacePaths:
    """Resolved file and directory locations for a mergen workspace."""

    root: Path

    @property
    def db_path(self) -> Path:
        return self.root / "workspace.db"

    @property
    def config_path(self) -> Path:
        return self.root / "config.toml"

    @property
    def imports_dir(self) -> Path:
        return self.root / "imports"

    @property
    def exports_dir(self) -> Path:
        return self.root / "exports"

    @property
    def logs_dir(self) -> Path:
        return self.root / "logs"

    @property
    def cache_dir(self) -> Path:
        return self.root / "cache"

    @property
    def adapters_dir(self) -> Path:
        return self.root / "adapters"

    def ensure_layout(self, write_default_config: bool = True) -> bool:
        """Create required directories and default config.toml if absent.

        Returns True when config.toml was newly created.
        """
        for directory in (
            self.root,
            self.imports_dir,
            self.exports_dir,
            self.logs_dir,
            self.cache_dir,
            self.adapters_dir,
        ):
            directory.mkdir(parents=True, exist_ok=True)

        created_config = False
        if write_default_config and not self.config_path.exists():
            self.config_path.write_text(DEFAULT_CONFIG_TOML, encoding="utf-8")
            created_config = True
        return created_config


def _os_default_data_dir() -> Path:
    if sys.platform == "win32":
        local_app_data = os.environ.get("LOCALAPPDATA")
        if local_app_data:
            return Path(local_app_data) / "mergen"
        return Path.home() / "AppData" / "Local" / "mergen"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "mergen"
    xdg_data = os.environ.get("XDG_DATA_HOME")
    if xdg_data:
        return Path(xdg_data) / "mergen"
    return Path.home() / ".local" / "share" / "mergen"


def _find_repo_root() -> Path | None:
    """Detect editable repo checkout root regardless of current working directory."""
    for candidate in (Path.cwd().resolve(), Path(__file__).resolve().parents[3]):
        if (candidate / "pyproject.toml").exists() and (candidate / "src" / "mergen").exists():
            return candidate
    return None


def resolve_workspace_path(explicit: Path | str | None = None) -> WorkspacePaths:
    """Resolve workspace path with precedence: CLI flag > env var > repo ./data > OS dir."""
    if explicit is not None:
        return WorkspacePaths(root=Path(explicit).expanduser().resolve())

    env_val = os.environ.get(WORKSPACE_ENV_VAR)
    if env_val:
        return WorkspacePaths(root=Path(env_val).expanduser().resolve())

    # During local R&D inside the repo, keep workspace.db under <repo>/data (gitignored).
    repo_root = _find_repo_root()
    if repo_root is not None:
        return WorkspacePaths(root=repo_root / "data")

    return WorkspacePaths(root=_os_default_data_dir())


def load_env_file(env_path: Path | None = None) -> dict[str, str]:
    """Read key=value pairs from a local .env file without mutating os.environ."""
    if env_path is not None:
        path = env_path
    else:
        repo_root = _find_repo_root()
        path = (repo_root / ".env") if repo_root is not None else (Path.cwd() / ".env")
    if not path.exists():
        return {}

    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, raw_value = stripped.split("=", 1)
        clean_key = key.strip()
        if clean_key:
            values[clean_key] = raw_value.strip().strip('"').strip("'")
    return values
