import asyncio
import json
import logging
import sqlite3
from time import time

import discord

log = logging.getLogger("rio")


async def refresh_settings_catalog(client):
    """Publish channel choices per administrator, using current Discord permissions."""
    while not client.stopping:
        if not client.is_ready():
            await asyncio.sleep(10)
            continue
        catalog = {}
        try:
            for guild in client.guilds:
                if guild.me is None:
                    continue
                channels = [channel for channel in guild.text_channels
                            if channel.permissions_for(guild.me).view_channel]
                for user_id in client.settings.bot_admin_ids:
                    try:
                        member = guild.get_member(user_id) or await guild.fetch_member(user_id)
                    except discord.HTTPException:
                        continue
                    visible = [{"id": str(channel.id), "name": channel.name}
                               for channel in channels if channel.permissions_for(member).view_channel]
                    catalog.setdefault(str(user_id), []).append({
                        "id": str(guild.id), "name": guild.name, "channels": visible,
                    })
            with client.store.db:
                client.store.db.execute("""
                    CREATE TABLE IF NOT EXISTS console_settings_catalog (
                        actor_id TEXT PRIMARY KEY, measured_at REAL NOT NULL, catalog TEXT NOT NULL
                    )
                """)
                client.store.db.execute("DELETE FROM console_settings_catalog")
                client.store.db.executemany(
                    "INSERT INTO console_settings_catalog VALUES (?, ?, ?)",
                    [(actor, time(), json.dumps(guilds, ensure_ascii=False)) for actor, guilds in catalog.items()],
                )
        except sqlite3.Error:
            log.warning("Console settings catalog refresh deferred")
        await asyncio.sleep(90)
