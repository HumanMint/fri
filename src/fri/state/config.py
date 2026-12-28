from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Settings:
    db: Path
    guild_id: str
    owner_id: str
    runtime_token: str
    worker_token: str
    deploy_token: str
    workshop_channel_id: str = ''
    fri_token: str = ''
    runtime_guild_id: str = ''
    agent_channels: str = ''
    agent_history_channels: str = ''
    agent_role_id: str = ''
    test_guild_id: str = ''
    test_channel_id: str = ''
    web_search_enabled: bool = False
    command_channel_id: str = ''
    meme_channel_ids: str = ''
    status_context_channels: str = ''
    worker: bool = True  # A coding worker holds worker_token.

    def status_context_allowed(self, guild, channel):
        return bool(channel and guild == self.guild_id and channel in self.status_context_channels.split(','))

    def meme_channel_allowed(self, guild, channel):
        return bool(channel and guild == self.guild_id and channel in self.meme_channel_ids.split(','))

    def chat_channel_allowed(self, guild, channel):
        if not guild or not channel:
            return False
        return guild == self.guild_id and channel in {self.workshop_channel_id, *self.agent_channels.split(',')}
