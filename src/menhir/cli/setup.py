"""Idempotent post-install setup for a Menhir source checkout."""

from __future__ import annotations

import importlib
import json
import os
import platform
import re
import shutil
import stat
import subprocess
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated

import typer

from menhir.cli.hook import _entry_has_menhir_hook, install_hooks, installed_capture_state
from menhir.config.graph_backend_config import (
    FALKOR_EXTRA_SPEC,
    FALKOR_REQUIRED_VERSION,
    SETUP_BACKENDS,
    detect_prior_backend,
    falkor_runtime_status,
    resolve_effective_backend,
    resolve_env_file,
    resolve_falkor_db_path,
    validate_backend_options,
)
from menhir.config.settings_model import MemorySettings

# Compatibility re-exports: existing callers and tests import these names
# (including privates) from menhir.cli.setup.
from menhir.cli.cli_setup_core import (
    SETUP_PROVIDERS, _PROVIDER_KEYS, _PROVIDER_DEFAULTS, COMPOSE_NEO4J_KEYS, SetupError, SetupItem, _restrict_secret_file,
)
from menhir.cli.cli_setup_env import _split_env_line, _format_env_value, _is_interactive_stdin
from menhir.cli.cli_setup_falkor import (
    _falkor_runtime_status, _falkor_platform_note, _falkor_platform_warning, _install_falkor_runtime, _atomic_write_text,
)
from menhir.cli.cli_setup_envwrite import _GENERATED_ENV_HEADER, _GENERATED_COMPOSE, upsert_env_keys
from menhir.cli.cli_setup_discovery import (
    is_checkout, find_home, find_checkout, _run_git, _git_hooks_path, _is_managed_hooks_path, _claude_settings_path, _claude_hooks_installed,
)
from menhir.cli.cli_setup_apply import inspect_setup, apply_setup
from menhir.cli.cli_setup_interactive import (
    _install_windows_watchdog, _print_items, _prompt_fresh_backend, _confirm_backend_switch, _ensure_falkor_runtime, _prepare_backend_selection, _resolve_capture_turns,
)
from menhir.cli.cli_setup_command import setup

__all__ = [
    'SetupError',
    'SetupItem',
    'SETUP_PROVIDERS',
    '_PROVIDER_KEYS',
    '_PROVIDER_DEFAULTS',
    'COMPOSE_NEO4J_KEYS',
    '_split_env_line',
    '_format_env_value',
    '_is_interactive_stdin',
    '_falkor_runtime_status',
    '_falkor_platform_note',
    '_falkor_platform_warning',
    '_install_falkor_runtime',
    '_atomic_write_text',
    'upsert_env_keys',
    '_GENERATED_ENV_HEADER',
    '_GENERATED_COMPOSE',
    'is_checkout',
    'find_home',
    'find_checkout',
    '_run_git',
    '_git_hooks_path',
    '_is_managed_hooks_path',
    '_claude_settings_path',
    '_claude_hooks_installed',
    'inspect_setup',
    'apply_setup',
    '_install_windows_watchdog',
    '_print_items',
    '_prompt_fresh_backend',
    '_confirm_backend_switch',
    '_ensure_falkor_runtime',
    '_prepare_backend_selection',
    '_resolve_capture_turns',
    'setup',
    '_restrict_secret_file',
    'annotations',
    'importlib',
    'json',
    'os',
    'platform',
    're',
    'shutil',
    'stat',
    'subprocess',
    'sys',
    'tomllib',
    'dataclass',
    'Path',
    'Annotated',
    'typer',
    '_entry_has_menhir_hook',
    'install_hooks',
    'installed_capture_state',
    'FALKOR_EXTRA_SPEC',
    'FALKOR_REQUIRED_VERSION',
    'SETUP_BACKENDS',
    'detect_prior_backend',
    'falkor_runtime_status',
    'resolve_effective_backend',
    'resolve_env_file',
    'resolve_falkor_db_path',
    'validate_backend_options',
    'MemorySettings',
]
