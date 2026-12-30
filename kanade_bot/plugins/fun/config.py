from pathlib import Path

from nonebot import get_plugin_config, require
from pydantic import BaseModel

from kanade_bot.utils.schema import AttrDocModel, ConfigRegistry

require("nonebot_plugin_localstore")
from nonebot_plugin_localstore import (
    get_plugin_cache_dir,
    get_plugin_cache_file,
    get_plugin_config_file,
    get_plugin_data_file,
)


class ScopedConfig(AttrDocModel):
    ciallo_image_file: str = "宵崎奏Ciallo.webp"
    """Ciallo表情图片名"""

    plus_one_threshold: int = 0
    """+1功能的触发阈值，需要连续 n 个不同用户发送相同消息才触发，小于等于0表示禁用"""

    duanzi_list_file: str = "duanzi.json"
    """段子(史)JSON列表文件名"""

    lolicon_proxy: str = "i.yuki.sh"
    """Lolicon API 图片代理"""
    waifu_cache_file: str = "waifu_cache.json"
    """缓存数据文件路径"""

    tarot_data_file: str = "tarot.json"
    """塔罗牌数据文件路径"""
    tarot_image_dir: str = "BilibiliTarot"
    """塔罗牌图片目录名"""
    tarot_render_cache_dir: str = "tarot_cache"
    """塔罗牌渲染缓存目录名，保存压缩后的正位/逆位牌面"""

    @property
    def ciallo_image_file_path(self) -> Path:
        """Ciallo表情图片文件路径"""
        return get_plugin_config_file(self.ciallo_image_file)

    @property
    def duanzi_list_file_path(self) -> Path:
        """段子(史)JSON列表文件路径"""
        return get_plugin_data_file(self.duanzi_list_file)

    @property
    def waifu_cache_file_path(self) -> Path:
        """缓存数据文件路径"""
        return get_plugin_cache_file(self.waifu_cache_file)

    @property
    def tarot_data_file_path(self) -> Path:
        """塔罗牌数据文件路径"""
        return get_plugin_data_file(self.tarot_data_file)

    @property
    def tarot_image_dir_path(self) -> Path:
        """塔罗牌图片目录路径"""
        return get_plugin_data_file(self.tarot_image_dir)

    @property
    def tarot_render_cache_dir_path(self) -> Path:
        """塔罗牌渲染缓存目录路径"""
        return get_plugin_cache_dir() / self.tarot_render_cache_dir


class Config(BaseModel):
    fun: ScopedConfig = ScopedConfig()


ConfigRegistry.register_config_types(Config)

cfg = get_plugin_config(Config).fun
