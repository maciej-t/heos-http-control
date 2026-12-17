import copy
import importlib.util
import io
import json
from pathlib import Path
import socketserver
import threading
import unittest
from unittest.mock import MagicMock, patch


spec = importlib.util.spec_from_file_location(
    'heos_http_control', Path(__file__).with_name('heos-http-control.py'))
heos = importlib.util.module_from_spec(spec)
spec.loader.exec_module(heos)


def speaker(pid, name):
    return dict(pid=pid, name=name)


def group(*players):
    return dict(gid=100, name='Group', players=[
        dict(p, role='leader' if index == 0 else 'member')
        for index, p in enumerate(players)
    ])


class ControlsTest(unittest.TestCase):
    def setUp(self):
        self.players = [speaker(1, 'Kitchen'), speaker(2, 'Office'), speaker(3, 'Bedroom'),
                        speaker(4, 'Patio')]
        self.groups = []
        self.states = {1: 'stop', 2: 'stop', 3: 'stop', 4: 'stop'}
        self.calls = []
        self.mock = patch.object(heos, 'execute_heos_command', side_effect=self.command).start()
        self.addCleanup(patch.stopall)
        self.client = heos.app.test_client()

    def command(self, command, ip, port, **params):
        self.calls.append((command, params))
        pid = params.get('pid')
        response = dict(message={})
        if command == 'player/get_players':
            response['payload'] = copy.deepcopy(self.players)
        elif command == 'group/get_groups':
            response['payload'] = copy.deepcopy(self.groups)
        elif command == 'player/get_play_state':
            response['message'] = dict(state=self.states[pid])
        elif command == 'player/set_play_state':
            # HEOS transport on a grouped speaker affects its entire group.
            affected = next((g['players'] for g in self.groups
                             if any(p['pid'] == pid for p in g['players'])), [dict(pid=pid)])
            for member in affected:
                self.states[member['pid']] = params['state']
        elif command == 'group/set_group':
            ids = [int(value) for value in pid.split(',')]
            self.groups = [g for g in self.groups
                           if not any(p['pid'] in ids for p in g['players'])]
            if len(ids) > 1:
                members = [next(p for p in self.players if p['pid'] == value) for value in ids]
                self.groups.append(group(*members))
                for value in ids:
                    self.states[value] = self.states[ids[0]]
        elif command in ('player/get_volume', 'player/set_volume'):
            response['message'] = dict(pid=str(pid), level=str(params.get('level', 25)))
        elif command in ('player/get_mute', 'player/set_mute'):
            response['message'] = dict(pid=str(pid), state=params.get('state', 'off'))
        elif command == 'player/get_now_playing_media':
            response['payload'] = dict(song='Example', artist='Artist')
        elif command not in ('player/play_next', 'player/play_previous'):
            self.fail('Unexpected command: ' + command)
        return response

    def mutations(self):
        return [(cmd, params) for cmd, params in self.calls
                if '/set_' in cmd or cmd in ('player/play_next', 'player/play_previous')]

    def test_resume_when_no_speaker_is_playing(self):
        response = self.client.post('/play?player=office')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json['action'], 'resumed')
        self.assertEqual(self.mutations(), [
            ('player/set_play_state', dict(pid=2, state='play'))])

    def test_join_first_playing_speaker(self):
        self.states.update({1: 'play', 3: 'play'})
        response = self.client.get('/play?pid=2')
        self.assertEqual(response.json['leader_pid'], 1)
        self.assertEqual(self.mutations(), [('group/set_group', dict(pid='1,2'))])

    def test_join_group_preserves_leader_and_all_members(self):
        # Discovery order does not necessarily put the group leader first.
        self.groups = [group(self.players[2], self.players[0])]
        self.states.update({1: 'play', 3: 'play'})
        response = self.client.post('/play?player=Office')
        self.assertEqual(response.json['action'], 'joined')
        self.assertEqual(self.mutations(), [('group/set_group', dict(pid='3,1,2'))])

    def test_already_playing_is_idempotent(self):
        self.groups = [group(self.players[0], self.players[1])]
        self.states.update({1: 'play', 2: 'play'})
        response = self.client.get('/play?pid=2')
        self.assertEqual(response.json['action'], 'already_playing')
        self.assertEqual(self.mutations(), [])

    def test_move_stopped_member_without_losing_old_members(self):
        self.groups = [group(*self.players[:3])]
        self.states[4] = 'play'
        response = self.client.get('/play?pid=2')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.mutations(), [
            ('group/set_group', dict(pid='1,3')),
            ('group/set_group', dict(pid='4,2'))])

    def test_move_stopped_leader_dissolves_old_group(self):
        self.groups = [group(*self.players[:3])]
        self.states[4] = 'play'
        response = self.client.get('/play?pid=1')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.mutations(), [
            ('group/set_group', dict(pid='1')),
            ('group/set_group', dict(pid='4,1'))])

    def test_stop_member_detaches_before_stopping(self):
        for size in (2, 3):
            with self.subTest(group_size=size):
                self.calls.clear()
                self.groups = [group(*self.players[:size])]
                self.states.update({1: 'play', 2: 'play', 3: 'play'})
                response = self.client.post('/stop?pid=2')
                self.assertEqual(response.status_code, 200)
                self.assertTrue(response.json['detached'])
                self.assertEqual(self.mutations(), [
                    ('group/set_group', dict(pid='1' if size == 2 else '1,3')),
                    ('player/set_play_state', dict(pid=2, state='stop'))])
                self.assertEqual(self.states[1], 'play')
                self.assertEqual(self.states[2], 'stop')

    def test_stop_leader_stops_every_member_but_keeps_group(self):
        self.groups = [group(self.players[2], self.players[0], self.players[1])]
        self.states = dict.fromkeys(self.states, 'play')
        response = self.client.get('/stop?player=Bedroom')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json['stopped_pids'], [3, 1, 2])
        self.assertEqual(self.mutations(), [
            ('player/set_play_state', dict(pid=pid, state='stop')) for pid in (3, 1, 2)])
        self.assertEqual(self.states, {1: 'stop', 2: 'stop', 3: 'stop', 4: 'play'})
        self.assertEqual(len(self.groups), 1)

    def test_stop_standalone(self):
        response = self.client.get('/stop?pid=2')
        self.assertFalse(response.json['detached'])
        self.assertEqual(self.mutations(), [
            ('player/set_play_state', dict(pid=2, state='stop'))])

    def test_detach_failure_does_not_stop_group(self):
        self.groups = [group(*self.players[:2])]
        original = self.mock.side_effect

        def fail_detach(command, *args, **kwargs):
            if command == 'group/set_group':
                raise heos.ControlError('Device rejected group update')
            return original(command, *args, **kwargs)

        self.mock.side_effect = fail_detach
        response = self.client.get('/stop?pid=2')
        self.assertEqual(response.status_code, 502)
        self.assertIn('rejected', response.json['error'])
        self.assertEqual(self.mutations(), [])

    def test_pause_and_track_controls_use_group_leader(self):
        self.groups = [group(self.players[2], self.players[1])]
        for action, command, params in (
                ('pause', 'player/set_play_state', dict(pid=3, state='pause')),
                ('next', 'player/play_next', dict(pid=3)),
                ('previous', 'player/play_previous', dict(pid=3))):
            with self.subTest(action=action):
                self.calls.clear()
                response = self.client.post('/' + action + '?pid=2')
                self.assertEqual(response.status_code, 200)
                self.assertEqual(self.mutations(), [(command, params)])

    def test_volume_and_mute_target_only_selected_speaker(self):
        self.groups = [group(*self.players[:2])]
        for path, command, params in (
                ('volume&level=0', 'player/set_volume', dict(pid=2, level=0)),
                ('volume&level=100', 'player/set_volume', dict(pid=2, level=100)),
                ('mute&state=on', 'player/set_mute', dict(pid=2, state='on')),
                ('mute&state=off', 'player/set_mute', dict(pid=2, state='off'))):
            with self.subTest(path=path):
                self.calls.clear()
                action, query = path.split('&', 1)
                response = self.client.post('/' + action + '?pid=2&' + query)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(self.mutations(), [(command, params)])
        self.assertEqual(self.client.get('/volume?pid=2').json['volume']['level'], '25')
        self.assertEqual(self.client.get('/mute?pid=2').json['mute']['state'], 'off')

    def test_status_and_discovery(self):
        self.groups = [group(*self.players[:2])]
        self.states[1] = 'play'
        response = self.client.get('/status?pid=2')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json['state'], 'play')
        self.assertEqual(response.json['volume'], 25)
        self.assertEqual(response.json['mute'], 'off')
        self.assertEqual(response.json['now_playing']['song'], 'Example')
        self.assertEqual(response.json['group'], self.groups[0])
        self.assertEqual(len(self.client.get('/status').json['players']), 4)
        self.assertEqual(self.client.get('/players').json['players'], self.players)
        self.assertEqual(self.client.get('/groups').json['groups'], self.groups)

    def test_bad_requests_do_not_contact_device(self):
        for path in ('/play', '/stop?port=x', '/status?port=0',
                     '/volume?pid=1&level=-1', '/volume?pid=1&level=101',
                     '/volume?pid=1&level=1.5', '/mute?pid=1&state=yes',
                     '/play?pid=1&proto=AVR'):
            with self.subTest(path=path):
                self.calls.clear()
                response = self.client.get(path)
                self.assertEqual(response.status_code, 400)
                self.assertEqual(self.calls, [])

    def test_unknown_and_ambiguous_names(self):
        self.assertEqual(self.client.get('/play?player=Unknown').status_code, 404)
        self.players[1]['name'] = 'Kitchen'
        self.assertEqual(self.client.get('/play?player=kitchen').status_code, 409)
        self.assertEqual(self.client.get('/play?pid=2').status_code, 200)

    def test_connection_override(self):
        self.client.get('/players?ip=192.0.2.1&port=1256')
        self.mock.assert_called_once_with('player/get_players', '192.0.2.1', 1256)

    def test_invalid_discovery_returns_gateway_error(self):
        self.groups = [dict(players=[dict(pid=1, name='Kitchen', role='member')])]
        response = self.client.get('/stop?pid=1')
        self.assertEqual(response.status_code, 502)
        self.assertEqual(self.mutations(), [])

    def test_raw_endpoint_remains_compatible(self):
        with patch.object(heos, 'execute_denon_command', return_value='PWON') as raw:
            response = self.client.get('/?ip=192.0.2.1&port=23&proto=AVR&command=PW?')
            self.assertEqual(response.data, b'PWON\r\n')
            raw.assert_called_once_with('PW?', '192.0.2.1', 23, 'AVR')
        with patch.object(heos, 'execute_denon_command', return_value='{}') as raw:
            self.client.get('/')
            self.assertEqual(raw.call_args.args[0], 'heos://player/get_players')


class TransportTest(unittest.TestCase):
    def response(self, command='player/get_play_state', result='success', message='pid=1&state=play'):
        return json.dumps(dict(heos=dict(command=command, result=result, message=message))).encode() + b'\r\n'

    def connect(self, data):
        sock = MagicMock()
        sock.makefile.return_value = io.BytesIO(data)
        connection = patch.object(heos.socket, 'create_connection').start()
        self.addCleanup(patch.stopall)
        connection.return_value.__enter__.return_value = sock
        return sock

    def test_skip_events_and_pending_response(self):
        sock = self.connect(
            self.response(command='event/player_state_changed') +
            self.response(message='command under process') + self.response())
        response = heos.execute_heos_command('player/get_play_state', '192.0.2.1', 1255, pid=1)
        self.assertEqual(response['message'], dict(pid='1', state='play'))
        sock.sendall.assert_called_once_with(b'heos://player/get_play_state?pid=1\r\n')

    def test_group_leader_order_is_preserved_on_wire(self):
        sock = self.connect(self.response(command='group/set_group', message='gid=1'))
        heos.execute_heos_command('group/set_group', '192.0.2.1', 1255, pid='3,1,2')
        sock.sendall.assert_called_once_with(b'heos://group/set_group?pid=3,1,2\r\n')

    def test_rejection_and_invalid_responses_raise(self):
        for data in (self.response(result='fail', message='eid=5&text=Invalid player'),
                     b'', b'{}\r\n', b'not-json\r\n', b'{"heos":',
                     self.response(message=None)):
            with self.subTest(data=data):
                self.connect(data)
                with self.assertRaises(heos.ControlError):
                    heos.execute_heos_command('player/get_play_state', '192.0.2.1', 1255)

    def test_connection_timeout_is_gateway_error(self):
        with patch.object(heos.socket, 'create_connection', side_effect=TimeoutError('timeout')):
            with self.assertRaisesRegex(heos.ControlError, 'timeout'):
                heos.execute_heos_command('player/get_players', '192.0.2.1', 1255)

    def test_events_do_not_extend_command_deadline(self):
        self.connect(self.response(command='event/player_state_changed'))
        with patch.object(heos.time, 'monotonic', side_effect=[0, 1, 6]):
            with self.assertRaisesRegex(heos.ControlError, 'Timed out'):
                heos.execute_heos_command('player/get_players', '192.0.2.1', 1255)

    def test_real_socket_handles_fragmented_response_and_events(self):
        requests = []
        data = (self.response(command='event/player_state_changed') +
                self.response(message='command under process') + self.response())

        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                requests.append(self.rfile.readline())
                for offset in range(0, len(data), 7):
                    self.wfile.write(data[offset:offset + 7])
                    self.wfile.flush()

        with socketserver.TCPServer(('127.0.0.1', 0), Handler) as server:
            server.timeout = 2
            thread = threading.Thread(target=server.handle_request, daemon=True)
            thread.start()
            try:
                response = heos.execute_heos_command(
                    'player/get_play_state', '127.0.0.1', server.server_address[1], pid=1)
            finally:
                thread.join(timeout=3)
            self.assertFalse(thread.is_alive())
        self.assertEqual(response['message']['state'], 'play')
        self.assertEqual(requests, [b'heos://player/get_play_state?pid=1\r\n'])


if __name__ == '__main__':
    unittest.main()
