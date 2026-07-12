"""
Load private configuration for the voltaire tickle-stick pipelines.

Resolution rules:
  - Non-secret scalars: env var → macOS Keychain (same name) → default.
  - Secrets (e.g. SENTRY_AUTH_TOKEN): strict 1Password only, via `op read`.
    The voltaire host bootstraps OP_SERVICE_ACCOUNT_TOKEN from Keychain at
    startup (see src/index.ts); child processes inherit it via execFile's
    default env passthrough.
  - Static pipeline config (featureSchedule): read from tickle-stick.yaml.
  - Repo/Sentry registry: read from the workspace-level project registry at
    ~/Code/code-workspace-config/docs/project-registry.yaml — single source of truth shared with
    LLM agents. Both `sentry.repoMap` and `sentryTrafficTier` are derived
    from it.
"""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path


def _keychain_get(service: str) -> str:
    """Read a value from macOS Keychain by service name. Returns '' on miss."""
    try:
        result = subprocess.run(
            ["security", "find-generic-password", "-s", service, "-w"],
            capture_output=True, text=True, timeout=5,
        )
        if result.returncode == 0 and result.stdout.strip():
            return result.stdout.strip()
    except (FileNotFoundError, subprocess.TimeoutExpired):
        pass
    return ""


def _resolve(env_var: str, default: str = "") -> str:
    """Resolve a config value: env var → Keychain (same name) → default."""
    val = os.environ.get(env_var, "")
    if val:
        return val
    val = _keychain_get(env_var)
    if val:
        return val
    return default


def _op_read(uri: str) -> str:
    """Read a secret from 1Password via `op read`.

    Requires OP_SERVICE_ACCOUNT_TOKEN in env — bootstrapped by the voltaire
    host from Keychain (src/index.ts) and inherited by child processes via
    execFile's default env passthrough. Strict 1Password only — no Keychain
    fallback, matching the host-side policy in src/env.ts.
    """
    if not os.environ.get("OP_SERVICE_ACCOUNT_TOKEN"):
        return ""
    try:
        result = subprocess.run(
            ["op", "read", uri],
            capture_output=True, text=True, timeout=10,
        )
        if result.returncode == 0 and result.stdout.strip():
            return result.stdout.strip()
    except (FileNotFoundError, subprocess.TimeoutExpired):
        pass
    return ""


def load_private_config(config_dir: Path | None = None) -> dict:
    """Load config from env/Keychain/1Password/registry."""
    return {
        "github": {
            "owner": _resolve("GITHUB_OWNER"),
        },
        "sentry": {
            "org": _resolve("SENTRY_ORG", "kromatic"),
            "baseUrl": _resolve("SENTRY_BASE_URL", "https://sentry.io"),
            "repoMap": _derive_repo_map(),
            "auth": _op_read("op://Agent Tools/Sentry Auth Token/credential"),
        },
        "budget": {
            "maxDailySpend": float(_resolve("MAX_DAILY_SPEND", "3.0")),
            "maxWeeklySpend": float(_resolve("MAX_WEEKLY_SPEND", "15.0")),
        },
        "repoMaintenance": {
            "dailyRepos": _load_daily_repos(),
            "weeklyDay": int(_resolve("WEEKLY_DAY", "3")),
        },
        "featureSchedule": _load_tickle_stick_config("featureSchedule", {"daily": [], "weekly": {}}),
        "sentryTrafficTier": _derive_sentry_traffic_tier(),
    }


def _load_daily_repos() -> set[str]:
    """Load daily repos from DAILY_REPOS env var (comma-separated)."""
    env_repos = _resolve("DAILY_REPOS")
    if env_repos:
        return set(r.strip() for r in env_repos.split(",") if r.strip())
    return set()


# ── Project registry (workspace-level, shared with LLM agents) ───────────────

_registry_cache: dict | None = None


def _load_project_registry() -> dict:
    """Load and cache the workspace-level project registry.

    Source of truth for repo ↔ Sentry project ↔ traffic tier ↔ launch status.
    Lives at ~/Code/code-workspace-config/docs/project-registry.yaml so tickle-stick pipelines and
    any LLM agent (Voltaire, box-claude, Claude Code) read the same file.
    """
    global _registry_cache
    if _registry_cache is not None:
        return _registry_cache

    config_dir = os.environ.get("WORKSPACE_CONFIG_DIR")
    base = Path(config_dir) if config_dir else Path.home() / "Code" / "code-workspace-config"
    path = base / "docs" / "project-registry.yaml"
    if not path.exists():
        _registry_cache = {"projects": []}
        return _registry_cache

    # Use node to parse YAML → JSON (the yaml npm package is already a voltaire dep)
    try:
        scripts_dir = Path(__file__).resolve().parent
        result = subprocess.run(
            ["node", "-e",
             "const{parse}=require('yaml');"
             "const fs=require('fs');"
             f"const d=parse(fs.readFileSync('{path}','utf8'));"
             "process.stdout.write(JSON.stringify(d||{}))"],
            capture_output=True, text=True, timeout=5,
            cwd=str(scripts_dir.parent),
        )
        if result.returncode == 0 and result.stdout.strip():
            _registry_cache = json.loads(result.stdout)
            return _registry_cache
    except (subprocess.TimeoutExpired, FileNotFoundError, json.JSONDecodeError,
            OSError):
        pass

    _registry_cache = {"projects": []}
    return _registry_cache


def _derive_repo_map() -> dict[str, list[str]]:
    """Return {repo_slug: [sentryProjects]} from the registry."""
    reg = _load_project_registry()
    return {
        p["repo"]: list(p.get("sentryProjects") or [])
        for p in reg.get("projects", [])
        if p.get("repo") and p.get("sentryProjects")
    }


def _derive_sentry_traffic_tier() -> dict[str, list[str]]:
    """Return {high|medium|low: [sentryProjects]} from the registry."""
    tiers: dict[str, list[str]] = {"high": [], "medium": [], "low": []}
    for p in _load_project_registry().get("projects", []):
        tier = p.get("traffic", "low")
        for proj in p.get("sentryProjects") or []:
            tiers.setdefault(tier, []).append(proj)
    return tiers


_tickle_stick_cache: dict | None = None


def _load_tickle_stick_yaml() -> dict:
    """Load and cache tickle-stick.yaml. Returns tickleStick section or {}."""
    global _tickle_stick_cache
    if _tickle_stick_cache is not None:
        return _tickle_stick_cache

    scripts_dir = Path(__file__).resolve().parent
    yaml_path = scripts_dir.parent / "tickle-stick.yaml"
    if not yaml_path.exists():
        _tickle_stick_cache = {}
        return _tickle_stick_cache

    # Use node to parse YAML→JSON (the yaml npm package is already a dependency)
    try:
        result = subprocess.run(
            ["node", "-e",
             "const{parse}=require('yaml');"
             "const fs=require('fs');"
             f"const d=parse(fs.readFileSync('{yaml_path}','utf8'));"
             "process.stdout.write(JSON.stringify(d.tickleStick||{}))"],
            capture_output=True, text=True, timeout=5,
            cwd=str(scripts_dir.parent),
        )
        if result.returncode == 0 and result.stdout.strip():
            _tickle_stick_cache = json.loads(result.stdout)
            return _tickle_stick_cache
    except (subprocess.TimeoutExpired, FileNotFoundError, json.JSONDecodeError,
            OSError):
        pass

    _tickle_stick_cache = {}
    return _tickle_stick_cache


def _load_tickle_stick_config(key: str, default: dict | list) -> dict | list:
    """Load a static config section from tickle-stick.yaml.

    These live under tickleStick.<key> alongside the pipeline definitions.
    Falls back to default if the file or key is missing.
    """
    data = _load_tickle_stick_yaml()
    return data.get(key, default)
