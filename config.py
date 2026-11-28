"""Shared configuration loading for scanflow."""

import configparser
import os
import shutil
import sys

DEFAULT_CONFIG_PATHS = [
    "/etc/scanflow.conf",
    os.path.expanduser("~/.config/scanflow/scanflow.conf"),
    "./scanflow.conf",
]

REQUIRED_TOOLS = {
    "inotifywait": "inotify-tools",
    "ocrmypdf": "ocrmypdf",
    "pdftk": "pdftk",
}

# Python modules required per subcommand (module_name -> pip package)
REQUIRED_MODULES = {
    "watch": {},
    "ocr": {"fitz": "pymupdf"},
    "rename": {"fitz": "pymupdf", "requests": "requests"},
    "sort": {"fitz": "pymupdf", "requests": "requests",
             "simple_term_menu": "simple-term-menu"},
}


def find_config():
    """Search for the config file in default paths."""
    for path in DEFAULT_CONFIG_PATHS:
        if os.path.exists(path):
            return path
    return None


def load_config(config_path=None):
    """Load the configuration file."""
    if config_path is None:
        config_path = find_config()
        if config_path is None:
            print(
                "Error: No config file found. Searched in:\n  "
                + "\n  ".join(DEFAULT_CONFIG_PATHS),
                file=sys.stderr,
            )
            sys.exit(1)
    elif not os.path.exists(config_path):
        print(f"Error: Config file not found: {config_path}", file=sys.stderr)
        sys.exit(1)
    config = configparser.ConfigParser()
    config.read(config_path)
    return config


# Default subfolder names inside a watch set's input folder
WATCH_SUBDIRS = {"single": "single", "multi": "multi", "work": ".work", "failed": "failed"}


def _sub(base, value):
    """Resolve a subfolder setting: absolute paths are used as is, relative ones below base."""
    value = value.rstrip("/")
    return value if os.path.isabs(value) else os.path.join(base, value)


def get_watch_sections(config):
    """Extract watch directory configurations from [watch:*] sections.

    Current format (one input folder per user, everything else is derived from it):

        [watch:name]
        input  = /scans/user1        # contains single/ and multi/ written by the scanner
        output = /drive/inbox        # finished, renamed PDFs end up here
        # optional overrides, relative to input or absolute:
        # single = single
        # multi  = multi
        # work   = .work
        # failed = failed

    The older keys single_dir, multi_dir, output_dir and temp_dir are still accepted.
    """
    watches = []
    for section in config.sections():
        if not section.startswith("watch:"):
            continue
        name = section.split(":", 1)[1]
        get = lambda key: (config.get(section, key, fallback="") or "").strip() or None
        output = get("output") or get("output_dir")
        base = get("input")
        if base:
            base = base.rstrip("/")
            single = _sub(base, get("single") or WATCH_SUBDIRS["single"])
            multi = _sub(base, get("multi") or WATCH_SUBDIRS["multi"])
            work = _sub(base, get("work") or WATCH_SUBDIRS["work"])
            failed = _sub(base, get("failed") or WATCH_SUBDIRS["failed"])
        elif get("single_dir"):
            # Legacy format: absolute paths per folder
            single = get("single_dir").rstrip("/")
            base = os.path.dirname(single)
            multi = (get("multi_dir") or os.path.join(base, WATCH_SUBDIRS["multi"])).rstrip("/")
            work = (get("temp_dir") or os.path.join(single, ".scanflow-work")).rstrip("/")
            failed = _sub(base, get("failed") or WATCH_SUBDIRS["failed"])
        else:
            single = None
        if not (single and output):
            print(f"Warning: Incomplete watch config [{section}] (needs input and output), skipping",
                  file=sys.stderr)
            continue
        watches.append({
            "name": name,
            "input": base,
            "single_dir": single,
            "multi_dir": multi,
            "output_dir": output.rstrip("/"),
            "work_dir": work,
            "failed_dir": failed,
        })
    return watches


def check_dependencies(command=None):
    """Check that required external tools and Python modules are installed."""
    missing = []
    for tool, package in REQUIRED_TOOLS.items():
        if not shutil.which(tool):
            missing.append(package)
    if missing:
        print(f"Missing dependencies: {', '.join(missing)}", file=sys.stderr)
        print(f"Install with: apt install {' '.join(missing)}", file=sys.stderr)
        sys.exit(1)

    if command and command in REQUIRED_MODULES:
        import importlib
        missing_py = []
        for module, package in REQUIRED_MODULES[command].items():
            try:
                importlib.import_module(module)
            except ImportError:
                missing_py.append(package)
        if missing_py:
            print(f"Missing Python packages: {', '.join(missing_py)}", file=sys.stderr)
            print(f"Install with: pip3 install {' '.join(missing_py)}", file=sys.stderr)
            sys.exit(1)


def has_rename_config(config):
    """Check if AI rename is configured (provider + API key available)."""
    if not config.has_option("general", "provider"):
        return False
    provider = config.get("general", "provider")
    # Ollama needs no API key, just a model in [ollama] or [ollama:*]
    if provider == "ollama":
        if config.has_option("ollama", "model"):
            return True
        return any(s.startswith("ollama:") and config.has_option(s, "model")
                   for s in config.sections())
    # Check env var
    from modules.api import ENV_KEYS
    env_var = ENV_KEYS.get(provider)
    if env_var and os.environ.get(env_var):
        return True
    # Check config
    return config.has_option(provider, "api_key")
