from flask import Flask, jsonify, request
import json
import socket
import telnetlib
import threading
import time
from urllib.parse import parse_qsl, urlencode

app = Flask(__name__)

DENON_IP = '192.168.200.210' #Set your Denon Heos player IP if you do not want to use 'ip' in every query
DENON_PORT = 1255 #Default port for Denon Heos. Default port for Heos - 1255. Default port for AVR - 23.
DENON_CMD = 'player/get_players' #Example HEOS commands: 'player/get_players'. Example AVR command: 'PW?'
DENON_PROT = 'HEOS' #Default Heos (HEOS|AVR)
CONTROL_TIMEOUT = 5
control_lock = threading.RLock()


class ControlError(Exception):
    def __init__(self, message, status=502):
        super().__init__(message)
        self.status = status


@app.errorhandler(ControlError)
def control_error(error):
    app.logger.warning("HEOS control failed: %s", error)
    return jsonify(error=str(error)), error.status


def connection_options():
    ip = request.args.get('ip', DENON_IP)
    try:
        port = int(request.args.get('port', DENON_PORT))
    except ValueError:
        raise ControlError("port must be an integer between 1 and 65535", 400)
    if not ip or not 1 <= port <= 65535:
        raise ControlError("A host and a port between 1 and 65535 are required", 400)
    return ip, port


def execute_heos_command(command, ip, port, **params):
    query = '?' + urlencode(params, safe=',') if params else ''
    deadline = time.monotonic() + CONTROL_TIMEOUT
    try:
        with socket.create_connection((ip, port), timeout=CONTROL_TIMEOUT) as sock:
            sock.sendall(('heos://' + command + query + '\r\n').encode('ascii'))
            with sock.makefile('rb') as stream:
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError("Timed out waiting for " + command)
                    sock.settimeout(remaining)
                    line = stream.readline(1024 * 1024)
                    if not line or not line.endswith(b'\r\n'):
                        raise ControlError("Incomplete HEOS response for " + command)
                    response = json.loads(line)
                    if not isinstance(response, dict) or not isinstance(response.get('heos'), dict):
                        raise ControlError("Invalid HEOS response for " + command)
                    heos = response['heos']
                    if heos.get('command') != command:
                        continue
                    message = heos.get('message', '')
                    if not isinstance(message, str):
                        raise ControlError("Invalid HEOS message for " + command)
                    if heos.get('result') != 'success':
                        raise ControlError("HEOS rejected {}: {}".format(command, message))
                    if 'command under process' in message.lower():
                        continue
                    response['message'] = dict(parse_qsl(message, keep_blank_values=True))
                    return response
    except (OSError, EOFError, UnicodeError, ValueError) as error:
        raise ControlError("HEOS {} failed: {}".format(command, error)) from error


class HeosControl:
    def __init__(self, ip, port):
        self.ip = ip
        self.port = port

    def command(self, command, **params):
        return execute_heos_command(command, self.ip, self.port, **params)

    def payload(self, command):
        payload = self.command(command).get('payload')
        if not isinstance(payload, list):
            raise ControlError("Missing or invalid payload for " + command)
        for item in payload:
            if not isinstance(item, dict):
                raise ControlError("Invalid item in " + command)
            members = [item] if command == 'player/get_players' else item.get('players')
            if not isinstance(members, list) or not members:
                raise ControlError("Missing players in " + command)
            for player in members:
                if (not isinstance(player, dict)
                        or not isinstance(player.get('name'), str)
                        or isinstance(player.get('pid'), bool)
                        or not isinstance(player.get('pid'), (str, int))
                        or not str(player['pid']).lstrip('-').isdigit()):
                    raise ControlError("Invalid player in " + command)
            if command == 'group/get_groups':
                self.members(item)
        return payload

    def select(self, players):
        selector = request.args.get('player', request.args.get('pid'))
        if not selector:
            raise ControlError("Specify a speaker using player=<name or id> or pid=<id>", 400)
        matches = [p for p in players if str(p['pid']) == selector]
        if not matches:
            matches = [p for p in players if p['name'].casefold() == selector.casefold()]
        if not matches:
            raise ControlError("Speaker not found: " + selector, 404)
        if len(matches) != 1:
            raise ControlError("Speaker name is ambiguous; use its player ID", 409)
        return matches[0]

    def group_for(self, player, groups):
        return next((g for g in groups if any(
            str(p['pid']) == str(player['pid']) for p in g['players']
        )), None)

    def members(self, group):
        leaders = [p for p in group['players'] if p.get('role') == 'leader']
        if len(leaders) != 1:
            raise ControlError("HEOS group must have exactly one leader")
        leader = leaders[0]
        return [leader] + [p for p in group['players'] if p is not leader]

    def leader(self, player, groups):
        group = self.group_for(player, groups)
        return self.members(group)[0] if group else player

    def state(self, player):
        message = self.command('player/get_play_state', pid=player['pid'])['message']
        if message.get('state') not in ('play', 'pause', 'stop'):
            raise ControlError("Missing or invalid HEOS playback state")
        return message['state']

    def set_state(self, player, state):
        self.command('player/set_play_state', pid=player['pid'], state=state)

    def set_group(self, players):
        self.command('group/set_group', pid=','.join(str(p['pid']) for p in players))

    def detach(self, player, group):
        members = self.members(group)
        if str(members[0]['pid']) == str(player['pid']):
            self.set_group([player])
        else:
            self.set_group([p for p in members if str(p['pid']) != str(player['pid'])])

    def play(self, player, players, groups):
        own_leader = self.leader(player, groups)
        if self.state(own_leader) == 'play':
            return dict(action='already_playing', leader_pid=own_leader['pid'])
        checked = {str(own_leader['pid'])}
        for candidate in players:
            leader = self.leader(candidate, groups)
            if str(leader['pid']) in checked:
                continue
            checked.add(str(leader['pid']))
            if self.state(leader) != 'play':
                continue
            old_group = self.group_for(player, groups)
            if old_group:
                self.detach(player, old_group)
            group = self.group_for(leader, groups)
            members = self.members(group) if group else [leader]
            self.set_group(members + [player])
            return dict(action='joined', leader_pid=leader['pid'])
        self.set_state(own_leader, 'play')
        return dict(action='resumed', leader_pid=own_leader['pid'])

    def stop(self, player, groups):
        group = self.group_for(player, groups)
        if group:
            members = self.members(group)
            if str(members[0]['pid']) == str(player['pid']):
                for member in members:
                    self.set_state(member, 'stop')
                return dict(action='group_stopped', stopped_pids=[p['pid'] for p in members])
            self.detach(player, group)
        self.set_state(player, 'stop')
        return dict(action='stopped', detached=group is not None)

    def status(self, player, groups):
        volume = self.command('player/get_volume', pid=player['pid'])['message']
        mute = self.command('player/get_mute', pid=player['pid'])['message']
        media = self.command('player/get_now_playing_media', pid=player['pid']).get('payload')
        try:
            level = int(volume['level'])
        except (KeyError, ValueError):
            raise ControlError("Missing or invalid HEOS volume")
        if not 0 <= level <= 100 or mute.get('state') not in ('on', 'off') or not isinstance(media, dict):
            raise ControlError("Invalid HEOS volume, mute, or media response")
        return dict(player=player, state=self.state(self.leader(player, groups)),
                    volume=level, mute=mute['state'],
                    now_playing=media, group=self.group_for(player, groups))


@app.route('/players', methods=['GET'])
@app.route('/groups', methods=['GET'])
@app.route('/status', methods=['GET'])
@app.route('/play', methods=['GET', 'POST'])
@app.route('/stop', methods=['GET', 'POST'])
@app.route('/pause', methods=['GET', 'POST'])
@app.route('/next', methods=['GET', 'POST'])
@app.route('/previous', methods=['GET', 'POST'])
@app.route('/volume', methods=['GET', 'POST'])
@app.route('/mute', methods=['GET', 'POST'])
def control():
    if request.args.get('proto', 'HEOS') != 'HEOS':
        raise ControlError("Speaker controls support HEOS only; use / for raw AVR commands", 400)
    action = request.path[1:]
    level = request.args.get('level')
    mute = request.args.get('state')
    if action == 'volume' and level is not None:
        try:
            level = int(level)
        except ValueError:
            raise ControlError("level must be an integer between 0 and 100", 400)
        if not 0 <= level <= 100:
            raise ControlError("level must be an integer between 0 and 100", 400)
    if action == 'mute' and mute is not None and mute not in ('on', 'off'):
        raise ControlError("Mute state must be on or off", 400)
    if action not in ('players', 'groups', 'status') and not (
            request.args.get('player') or request.args.get('pid')):
        raise ControlError("Specify a speaker using player=<name or id> or pid=<id>", 400)
    client = HeosControl(*connection_options())
    # Keep read/modify/write group operations together within this server process.
    with control_lock:
        if action in ('players', 'groups'):
            return jsonify({action: client.payload(
                'player/get_players' if action == 'players' else 'group/get_groups')})
        players = client.payload('player/get_players')
        if action == 'status' and not (request.args.get('player') or request.args.get('pid')):
            groups = client.payload('group/get_groups')
            return jsonify(players=[client.status(p, groups) for p in players])
        player = client.select(players)
        if action in ('volume', 'mute'):
            params = dict(pid=player['pid'])
            value = level if action == 'volume' else mute
            if value is not None:
                params['level' if action == 'volume' else 'state'] = value
            command = 'player/{}_{}'.format('set' if value is not None else 'get', action)
            return jsonify(player=player, **{action: client.command(command, **params)['message']})
        groups = client.payload('group/get_groups')
        if action == 'status':
            return jsonify(client.status(player, groups))
        if action == 'play':
            result = client.play(player, players, groups)
        elif action == 'stop':
            result = client.stop(player, groups)
        else:
            leader = client.leader(player, groups)
            if action == 'pause':
                client.set_state(leader, 'pause')
            else:
                client.command('player/play_' + action, pid=leader['pid'])
            result = dict(action=action, leader_pid=leader['pid'])
        return jsonify(player=player, **result)

def execute_denon_command(command, ip, port, proto):
    # HEOS responses are terminated with CRLF, plain AVR responses with a bare CR
    terminator = b'\r\n' if proto == 'HEOS' else b'\r'
    try:
        with telnetlib.Telnet(ip, port) as tn:
            tn.write(command.encode('ascii') + b'\r\n')
            response = tn.read_until(terminator, timeout=1).decode('utf-8')
        return response.strip()
    except Exception as e:
        return f"Error: {str(e)}"


@app.route('/', methods=['GET'])
def execute():
    denon_cmd = request.args.get('command', DENON_CMD)
    denon_ip, denon_port = connection_options()
    denon_proto = request.args.get('proto', DENON_PROT)
    if denon_proto == 'HEOS':
        denon_cmd = 'heos://'+denon_cmd
    result = execute_denon_command(denon_cmd, denon_ip, denon_port, denon_proto)
    # Normalize any CR/CRLF line endings before re-adding CRLF, to avoid duplicating blank lines
    resultnl = result.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\r\n")
    return resultnl+"\r\n"


if __name__ == '__main__':
    app.run(host='0.0.0.0', port=8080)
