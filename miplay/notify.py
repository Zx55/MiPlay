"""Server酱 3 push notification service."""

from __future__ import annotations

import asyncio
import logging
import re

import aiohttp

log = logging.getLogger("miplay")


class ServerChanNotifier:
    def __init__(self, send_key: str):
        self.send_key = send_key

    def _parse_uid(self) -> str | None:
        m = re.match(r"^sctp(\d+)t", self.send_key)
        return m.group(1) if m else None

    def _build_url(self) -> str | None:
        uid = self._parse_uid()
        if not uid:
            return None
        return f"https://{uid}.push.ft07.com/send/{self.send_key}.send"

    async def send(self, title: str, content: str = "") -> bool:
        url = self._build_url()
        if not url:
            log.warning("[ServerChan] send_key 为空或格式无效")
            return False

        try:
            async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=10)
            ) as session:
                async with session.post(url, data={"title": title, "desp": content}) as resp:
                    result = await resp.json()
                    if result.get("code") == 0:
                        log.info("[ServerChan] 推送成功: %s", title)
                        return True
                    log.warning("[ServerChan] 推送失败 [%s]: %s", resp.status, result)
                    return False
        except asyncio.CancelledError:
            return False
        except Exception as exc:
            log.warning("[ServerChan] 推送异常: %s", exc)
            return False

    async def notify_token_expired(self) -> bool:
        return await self.send(
            title="[MiPlay] 登录过期",
            content="小米账号 Token 已过期，请重新登录获取。",
        )

    async def notify_login_failed(self, reason: str = "") -> bool:
        return await self.send(
            title="[MiPlay] 登录失败",
            content=f"请检查配置信息：\n{reason}",
        )
