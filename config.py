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


def get_watch_sections(config):
    """Extract watch directory configurations from [watch:*] sections."""
    watches = []
    for section in config.sections():
        if section.startswith("watch:"):
            name = section.split(":", 1)[1]
            single_dir = config.get(section, "single_dir", fallback=None)
            multi_dir = config.get(section, "multi_dir", fallback=None)
            output_dir = config.get(section, "output_dir", fallback=None)
            publish_dir = config.get(section, "publish_dir", fallback=None)
            publish_tmp_dir = config.get(section, "publish_tmp_dir", fallback=None)
            if not all([single_dir, output_dir]):
                print(f"Warning: Incomplete watch config [{section}], skipping", file=sys.stderr)
                continue
            watches.append({
                "name": name,
                "single_dir": single_dir.rstrip("/"),
                "multi_dir": multi_dir.rstrip("/") if multi_dir else None,
                "output_dir": output_dir.rstrip("/"),
                "publish_dir": publish_dir.rstrip("/") if publish_dir else None,
                "publish_tmp_dir": publish_tmp_dir.rstrip("/") if publish_tmp_dir else None,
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
