from pydantic import Field

from kanade_bot.utils.schema import AttrDocModel, ConfigRegistry


class Config(AttrDocModel):
    api60s_base_urls: list[str] = Field(
        default=["https://60s.viki.moe"],
        min_length=1,
    )
    """60s API Base URL 列表，按优先级从高到低排列；靠前站点不可用时自动切换到靠后站点"""


ConfigRegistry.register_config_types(Config)
