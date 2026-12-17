from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import socket
import time
from dataclasses import replace
from pathlib import Path

import discord

from app.config import Config, WakeTarget
from app.data import IPRegistry, _atomic_write
from app.range_confirmation import outside_range
from app.security import check_all_permissions
from app.wol_discovery import discover_neighbors, valid_neighbor_mac

logger = logging.getLogger(__name__)
SEARCH_COOLDOWN_SECONDS = 10


def send_magic_packet(target: WakeTarget, prefix: str) -> None:
    network = ipaddress.IPv4Network(f'{prefix}.0/24')
    if ipaddress.IPv4Address(target.ip) not in network:
        raise ValueError('허용 대역 밖의 대상입니다.')
    mac = bytes.fromhex(target.mac.replace(':', ''))
    if len(mac) != 6 or mac[0] & 1 or mac == bytes(6):
        raise ValueError('유효한 PC MAC 주소가 아닙니다.')
    packet = b'\xff' * 6 + mac * 16
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:
        sender.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sender.settimeout(2)
        for _ in range(3):
            if sender.sendto(packet, (str(network.broadcast_address), 9)) != len(packet):
                raise OSError('Wake-on-LAN 패킷을 모두 보내지 못했습니다.')


class WakeCooldown(Exception):
    pass


class WakeService:
    def __init__(self, state_file: Path | None = None):
        self.sent_at: dict[str, float] = {}
        self.state_file = state_file
        self.neighbors: dict[str, str] = {}
        self.last_search: float | None = None
        self.searching = False
        if state_file is not None:
            try:
                data = json.loads(state_file.read_text(encoding='utf-8'))
                self.neighbors = {
                    str(ipaddress.IPv4Address(ip)): mac for ip, mac in data.items()
                    if isinstance(mac, str) and valid_neighbor_mac(mac)
                }
            except FileNotFoundError:
                pass
            except (OSError, ValueError, AttributeError):
                logger.exception('WoL 검색 기록을 읽지 못했습니다.')

    async def search(self, prefix: str, bounds: tuple[int, int]) -> tuple[int, int]:
        now = time.monotonic()
        if self.searching or (
            self.last_search is not None and now - self.last_search < SEARCH_COOLDOWN_SECONDS
        ):
            raise WakeCooldown(f'WoL 검색은 {SEARCH_COOLDOWN_SECONDS}초 간격으로 실행할 수 있습니다.')
        self.last_search = now
        self.searching = True
        try:
            found = await asyncio.to_thread(discover_neighbors, prefix, bounds)
            if not found:
                return 0, 0

            # A device seen at a new IP should not also appear at its former address.
            found_macs = set(found.values())
            updated = {
                ip: mac for ip, mac in self.neighbors.items()
                if mac not in found_macs or ip in found
            }
            updated.update(found)
            changed = sum(self.neighbors.get(ip) != mac for ip, mac in found.items())
            if updated != self.neighbors:
                if self.state_file is not None:
                    _atomic_write(self.state_file, updated)
                self.neighbors = updated
            return len(found), changed
        finally:
            self.searching = False

    def targets(self, config: Config, registry: IPRegistry) -> tuple[WakeTarget, ...]:
        network = ipaddress.IPv4Network(f'{config.ip_prefix}.0/24')
        targets = {target.ip: target for target in config.wol_targets}
        manual_ips = set(targets)
        manual_macs = {target.mac for target in targets.values()}
        bounds = config.ip_last_octet_range
        if bounds is not None:
            for ip, mac in self.neighbors.items():
                if (
                    ipaddress.IPv4Address(ip) in network and not outside_range(ip, bounds)
                    and ip not in targets and mac not in manual_macs
                ):
                    targets[ip] = WakeTarget(ip, mac, '미등록 장비')

        for user, entry in registry.get_all_entries():
            target = targets.get(entry.address)
            if target is not None:
                person = entry.person_name or user.display_name or user.username or '이름 미등록'
                device = entry.device_label or (
                    target.name if target.ip in manual_ips else '장비명 미등록'
                )
                targets[target.ip] = replace(target, name=f'{person} · {device}')
        return tuple(sorted(targets.values(), key=lambda target: ipaddress.IPv4Address(target.ip)))

    async def wake(self, target: WakeTarget, prefix: str) -> None:
        now = time.monotonic()
        previous = self.sent_at.get(target.mac)
        if previous is not None and now - previous < 30:
            raise WakeCooldown('방금 켜기 요청을 보냈습니다. 30초 후 다시 시도하세요.')
        # Reserve before yielding so simultaneous interactions share the cooldown.
        self.sent_at[target.mac] = now
        try:
            await asyncio.to_thread(send_magic_packet, target, prefix)
        except Exception:
            self.sent_at.pop(target.mac, None)
            raise


class WakeSelect(discord.ui.Select):
    def __init__(self, targets: tuple[WakeTarget, ...]):
        super().__init__(
            row=0,
            placeholder='켤 PC를 선택하세요',
            options=[discord.SelectOption(
                label=f'{target.ip.rsplit(".", 1)[-1]} · {" ".join(target.name.split())}'[:100],
                value=target.ip, description=target.ip,
            ) for target in targets],
        )
        self.offered = {target.ip: target for target in targets}

    async def callback(self, interaction: discord.Interaction) -> None:
        await self.view.wake(interaction, self.values[0], self.offered)


class WakeView(discord.ui.View):
    PAGE_SIZE = 25

    def __init__(self, bot, owner_id: int):
        super().__init__(timeout=300)
        self.bot = bot
        self.owner_id = owner_id
        self.targets = self.bot.wake_service.targets(self.bot.config, self.bot.registry)
        self.page = 0
        self.last_page = max(0, (len(self.targets) - 1) // self.PAGE_SIZE)
        if not self.last_page:
            self.remove_item(self.previous_page)
            self.remove_item(self.next_page)
        if self.targets:
            self.select = WakeSelect(self.targets[:self.PAGE_SIZE])
            self.add_item(self.select)
        self.previous_page.disabled = True

    def embed(self) -> discord.Embed:
        embed = discord.Embed(title='💡 PC 켜기', description='켤 PC를 선택하세요.', color=discord.Color.blue())
        if self.last_page:
            embed.set_footer(text=f'{self.page + 1} / {self.last_page + 1} 페이지')
        return embed

    async def change_page(self, interaction: discord.Interaction, offset: int) -> None:
        self.page = max(0, min(self.page + offset, self.last_page))
        start = self.page * self.PAGE_SIZE
        self.remove_item(self.select)
        self.select = WakeSelect(self.targets[start:start + self.PAGE_SIZE])
        self.add_item(self.select)
        self.previous_page.disabled = self.page == 0
        self.next_page.disabled = self.page == self.last_page
        await interaction.response.edit_message(embed=self.embed(), view=self)

    @discord.ui.button(label='이전', style=discord.ButtonStyle.secondary, row=1)
    async def previous_page(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.change_page(interaction, -1)

    @discord.ui.button(label='다음', style=discord.ButtonStyle.secondary, row=1)
    async def next_page(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.change_page(interaction, 1)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message('본인이 실행한 명령에서 PC를 선택해 주세요.', ephemeral=True)
            return False
        error, _ = check_all_permissions(interaction, self.bot.config.guilds)
        if error:
            await interaction.response.send_message(error, ephemeral=True)
            return False
        return True

    async def wake(self, interaction: discord.Interaction, address: str, offered: dict[str, WakeTarget]) -> None:
        error, _ = check_all_permissions(interaction, self.bot.config.guilds)
        if error or interaction.user.id != self.owner_id:
            await interaction.response.send_message(
                error or '본인이 실행한 명령에서 PC를 선택해 주세요.', ephemeral=True)
            return
        current = {target.ip: target for target in self.bot.wake_service.targets(self.bot.config, self.bot.registry)}
        target = current.get(address)
        if target is None or offered.get(address) != target:
            await interaction.response.send_message('대상 PC 설정이 바뀌었습니다. `/wakeonlan`을 다시 실행하세요.', ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        try:
            await self.bot.wake_service.wake(target, self.bot.config.ip_prefix)
        except WakeCooldown as exc:
            await interaction.followup.send(str(exc), ephemeral=True)
            return
        except Exception:
            logger.exception('Wake-on-LAN 전송 실패: actor_id=%s ip=%s', interaction.user.id, target.ip)
            await interaction.followup.send('❌ 켜기 요청을 보내지 못했습니다. 잠시 후 다시 시도하세요.', ephemeral=True)
            return
        logger.info('Wake-on-LAN 전송 완료: actor_id=%s ip=%s', interaction.user.id, target.ip)
        await interaction.followup.send(
            f'✅ `{target.ip}`에 켜기 요청을 보냈습니다. 잠시 후 PC에 접속해 보세요.', ephemeral=True)
