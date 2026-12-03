from pathlib import Path

from dotenv import load_dotenv
from dynaconf import Dynaconf

_CONFIG_DIR = Path(__file__).resolve().parent
_PACKAGE_DIR = _CONFIG_DIR.parent
PROJECT_ROOT = _PACKAGE_DIR.parent.parent

# Load .env without overwriting variables already set in the environment.
load_dotenv(PROJECT_ROOT / ".env", override=False)

_settings_files = [str(_PACKAGE_DIR / "settings.yaml")]
_secrets_file = _PACKAGE_DIR / ".secrets.yaml"
if _secrets_file.exists():
    _settings_files.append(str(_secrets_file))

settings = Dynaconf(
    load_dotenv=False,
    envvar_prefix="DYNACONF",
    settings_files=_settings_files,
    environments=True,
    default_env="default",
    core_loaders=["YAML"],
)
