import asyncio
import json
import os
import socket
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import test_connect
from app.config import WakeTarget, _load_wol_targets
from app.wakeonlan import WakeCooldown, WakeSelect, WakeService, WakeView, send_magic_packet
from app.wol_discovery import discover_neighbors


TARGET = WakeTarget('203.250.133.223', '58:11:22:46:4c:e9', '테스트 PC')


class WakeConfigTests(unittest.TestCase):
    def test_disabled_and_valid_targets(self):
        with patch.dict(os.environ, {'WOL_TARGETS': ''}):
            self.assertEqual(_load_wol_targets('203.250.133'), ())
        raw = json.dumps([{'ip': '223', 'mac': '58-11-22-46-4C-E9', 'name': '테스트 PC'}])
        with patch.dict(os.environ, {'WOL_TARGETS': raw}):
            self.assertEqual(_load_wol_targets('203.250.133'), (TARGET,))

    def test_invalid_configuration_rejected(self):
        row = {'ip': '223', 'mac': TARGET.mac}
        cases = ['not json', '{}', '[{}]', json.dumps([row] * 26), json.dumps([row, row])]
        for changes in [
            {'ip': '192.168.1.223'}, {'ip': '0'}, {'ip': '255'},
            {'mac': 'bad'}, {'mac': 'ff:ff:ff:ff:ff:ff'}, {'mac': '00:00:00:00:00:00'},
            {'mac': '01:11:22:33:44:55'}, {'name': 'x' * 81}, {'name': 'PC\nname'},
        ]:
            cases.append(json.dumps([{**row, **changes}]))
        for raw in cases:
            with self.subTest(raw=raw), patch.dict(os.environ, {'WOL_TARGETS': raw}):
                with self.assertRaisesRegex(ValueError, 'WOL_TARGETS'):
                    _load_wol_targets('203.250.133')


class PacketTests(unittest.TestCase):
    def test_packet_and_broadcast_destination(self):
        with patch('app.wakeonlan.socket.socket') as factory:
            sender = factory.return_value.__enter__.return_value
            sender.sendto.return_value = 102
            send_magic_packet(TARGET, '203.250.133')
        factory.assert_called_once_with(socket.AF_INET, socket.SOCK_DGRAM)
        sender.setsockopt.assert_called_once_with(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        self.assertEqual(sender.sendto.call_count, 3)
        packet, destination = sender.sendto.call_args.args
        self.assertEqual(destination, ('203.250.133.255', 9))
        self.assertEqual(packet, b'\xff' * 6 + bytes.fromhex('581122464ce9') * 16)

    def test_partial_send_is_failure(self):
        with patch('app.wakeonlan.socket.socket') as factory:
            factory.return_value.__enter__.return_value.sendto.return_value = 0
            with self.assertRaises(OSError):
                send_magic_packet(TARGET, '203.250.133')

    def test_outside_subnet_cannot_send(self):
        with patch('app.wakeonlan.socket.socket') as factory:
            with self.assertRaises(ValueError):
                send_magic_packet(replace(TARGET, ip='192.168.1.223'), '203.250.133')
            factory.assert_not_called()


class DiscoveryTests(unittest.TestCase):
    def test_probes_only_configured_range_and_ignores_cached_neighbors_outside_it(self):
        interface = {
            'ifname': 'eth0', 'flags': ['BROADCAST'],
            'addr_info': [{'local': '203.250.133.221', 'prefixlen': 24}],
        }
        neighbors = [
            {'dst': f'203.250.133.{n}', 'lladdr': TARGET.mac, 'state': ['REACHABLE']}
            for n in (219, 220, 221, 222, 223, 224)
        ]
        with (
            patch('app.wol_discovery._ip_json', side_effect=[
                [interface], [{'gateway': '203.250.133.222'}], neighbors,
            ]),
            patch('app.wol_discovery.socket.socket') as factory,
            patch('app.wol_discovery.time.sleep'),
        ):
            found = discover_neighbors('203.250.133', (220, 223))
        expected = {f'203.250.133.{n}': TARGET.mac for n in (220, 223)}
        sent = factory.return_value.__enter__.return_value.sendto.call_args_list
        self.assertEqual([call.args[-1][0] for call in sent], list(expected))
        self.assertEqual(found, expected)


class WakeServiceTests(unittest.IsolatedAsyncioTestCase):
    async def test_cooldown_shared_and_failed_send_can_retry(self):
        service = WakeService()
        with patch('app.wakeonlan.send_magic_packet', side_effect=OSError('network')):
            with self.assertRaises(OSError):
                await service.wake(TARGET, '203.250.133')
        with patch('app.wakeonlan.send_magic_packet') as send:
            await service.wake(TARGET, '203.250.133')
            with self.assertRaises(WakeCooldown):
                await service.wake(TARGET, '203.250.133')
            send.assert_called_once_with(TARGET, '203.250.133')

    async def test_simultaneous_requests_only_send_once(self):
        service = WakeService()
        started, finish = asyncio.Event(), asyncio.Event()

        async def delayed_send(*args):
            started.set()
            await finish.wait()

        with patch('app.wakeonlan.asyncio.to_thread', side_effect=delayed_send) as send:
            first = asyncio.create_task(service.wake(TARGET, '203.250.133'))
            await started.wait()
            try:
                with self.assertRaises(WakeCooldown):
                    await service.wake(TARGET, '203.250.133')
            finally:
                finish.set()
                await first
            self.assertEqual(send.call_count, 1)


class WakeCommandTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await test_connect.ConnectTests.asyncSetUp(self)
        self.bot.config = replace(self.bot.config, wol_targets=(TARGET,))
        self.bot.wake_service.wake = AsyncMock()

    asyncTearDown = test_connect.ConnectTests.asyncTearDown

    async def test_command_shows_dropdown_without_sending(self):
        self.assertIsNotNone(self.bot.tree.get_command('wakeonlan', guild=type('Guild', (), {'id': 1})()))
        await self.bot._handle_wakeonlan(self.i)
        args = self.i.followup.send.call_args.kwargs
        self.assertTrue(args['ephemeral'])
        self.assertIsInstance(args['view'], WakeView)
        select = args['view'].children[0]
        self.assertIsInstance(select, WakeSelect)
        self.assertEqual([option.value for option in select.options], [TARGET.ip])
        self.assertIn('223', select.options[0].label)
        self.bot.wake_service.wake.assert_not_awaited()
        args['view'].stop()

    async def test_select_sends_without_registering_or_claiming_power_on(self):
        view = WakeView(self.bot, 111)
        await view.wake(self.i, TARGET.ip, {TARGET.ip: TARGET})
        self.bot.wake_service.wake.assert_awaited_once_with(TARGET, '203.250.133')
        self.assertEqual(self.registry.count(), 0)
        self.assertIn('요청을 보냈습니다', self.i.followup.send.call_args.args[0])
        view.stop()

    async def test_rechecks_owner_permissions_and_current_configuration(self):
        view = WakeView(self.bot, 111)
        self.i.user.id = 222
        await view.wake(self.i, TARGET.ip, {TARGET.ip: TARGET})
        self.i.user.id = 111
        self.i.guild_id = 99
        await view.wake(self.i, TARGET.ip, {TARGET.ip: TARGET})
        self.i.guild_id = 1
        self.i.channel_id = 99
        await view.wake(self.i, TARGET.ip, {TARGET.ip: TARGET})
        self.i.channel_id = 2
        await view.wake(self.i, TARGET.ip, {})
        await view.wake(self.i, '203.250.133.224', {TARGET.ip: TARGET})
        self.bot.config = replace(self.bot.config, wol_targets=(replace(TARGET, mac='02:11:22:33:44:55'),))
        await view.wake(self.i, TARGET.ip, {TARGET.ip: TARGET})
        self.bot.wake_service.wake.assert_not_awaited()
        view.stop()

    async def test_disabled_or_wrong_channel_has_no_dropdown(self):
        self.bot.config = replace(self.bot.config, wol_targets=())
        await self.bot._handle_wakeonlan(self.i)
        self.assertNotIn('view', self.i.followup.send.call_args.kwargs)
        self.bot.config = replace(self.bot.config, wol_targets=(TARGET,))
        self.i.channel_id = 99
        await self.bot._handle_wakeonlan(self.i)
        self.assertNotIn('view', self.i.followup.send.call_args.kwargs)
        self.bot.wake_service.wake.assert_not_awaited()

    async def test_send_failure_and_cooldown_are_reported(self):
        view = WakeView(self.bot, 111)
        for failure, expected in [(WakeCooldown('30초 후 다시 시도하세요.'), '30초'), (OSError('offline'), '보내지 못했습니다')]:
            self.bot.wake_service.wake.side_effect = failure
            await view.wake(self.i, TARGET.ip, {TARGET.ip: TARGET})
            self.assertIn(expected, self.i.followup.send.call_args.args[0])
        view.stop()

    async def test_wolsearch_persists_and_members_can_wake_someone_elses_pc(self):
        state_file = Path(self.tmp.name) / 'state.wol.json'
        self.bot.wake_service.state_file = state_file
        self.bot.config = replace(self.bot.config, wol_targets=())
        self.registry.register(222, 'owner', 'Owner', TARGET.ip, '작업 PC', '홍길동')
        self.assertIsNotNone(self.bot.tree.get_command('wolsearch', guild=type('Guild', (), {'id': 1})()))
        with patch('app.wakeonlan.discover_neighbors', return_value={TARGET.ip: TARGET.mac}) as discover:
            self.i.channel_id = 99
            await self.bot._handle_wolsearch(self.i)
            discover.assert_not_called()
            self.i.channel_id = 2
            await self.bot._handle_wolsearch(self.i)
            discover.assert_not_called()
            self.assertIn('IP_LAST_OCTET_RANGE', self.i.followup.send.call_args.args[0])
            self.bot.config = replace(self.bot.config, ip_last_octet_range=(221, 254))
            await self.bot._handle_wolsearch(self.i)
            discover.assert_called_once_with('203.250.133', (221, 254))
            await self.bot._handle_wolsearch(self.i)
            discover.assert_called_once()
            self.assertIn('30초', self.i.followup.send.call_args.args[0])

        self.bot.wake_service = WakeService(state_file)
        self.bot.wake_service.wake = AsyncMock()
        await self.bot._handle_wakeonlan(self.i)
        view = self.i.followup.send.call_args.kwargs['view']
        self.addCleanup(view.stop)
        self.assertIn('홍길동 · 작업 PC', view.select.options[0].label)
        await view.wake(self.i, TARGET.ip, view.select.offered)
        self.bot.wake_service.wake.assert_awaited_once_with(
            replace(TARGET, name='홍길동 · 작업 PC'), '203.250.133',
        )
        self.assertEqual(self.registry.find_ip_owner(TARGET.ip).user_id, 222)

    async def test_discovered_targets_paginate_and_manual_targets_take_priority(self):
        self.bot.config = replace(self.bot.config, ip_last_octet_range=(10, 35))
        self.bot.wake_service.neighbors = {
            f'203.250.133.{n}': f'02:00:00:00:00:{n:02x}' for n in range(9, 37)
        }
        self.bot.wake_service.neighbors[TARGET.ip] = '02:00:00:00:01:00'
        view = WakeView(self.bot, self.i.user.id)
        self.addCleanup(view.stop)
        self.assertEqual(len(view.select.options), 25)
        self.i.response.edit_message = AsyncMock()
        await view.next_page.callback(self.i)
        self.assertEqual([option.value for option in view.select.options], ['203.250.133.35', TARGET.ip])
        self.assertEqual(view.select.offered[TARGET.ip], TARGET)
        self.assertTrue(view.next_page.disabled)

    async def test_search_updates_moved_binding_and_keeps_offline_devices(self):
        service = WakeService(Path(self.tmp.name) / 'state.wol.json')
        offline = {'203.250.133.224': '02:00:00:00:00:01'}
        service.neighbors = {TARGET.ip: TARGET.mac, **offline}
        found = {'203.250.133.225': TARGET.mac}
        with patch('app.wakeonlan.discover_neighbors', return_value=found):
            self.assertEqual(await service.search('203.250.133', (221, 254)), (1, 1))
        self.assertEqual(WakeService(service.state_file).neighbors, {**offline, **found})
