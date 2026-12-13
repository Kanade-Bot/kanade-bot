from nonebot import get_plugin_config

from .config import Config
from .failover import FailoverClient

cfg = get_plugin_config(Config)

client = FailoverClient(cfg.api60s_base_urls, timeout=20)
