Simple python app to control Heos via HTTP calls instead of telnet.

## Running

Use Python 3.8-3.12 (`telnetlib`, used by the original raw endpoint, was removed
in Python 3.13).

```sh
pip install -r requirements.txt
python heos-http-control.py
```

The server listens on port 8080. Set `DENON_IP` in the script to any HEOS speaker
on your network, or supply `ip` and optionally `port` on requests. The default
HEOS port is 1255. One connected speaker can discover and control the others.
The new speaker endpoints support HEOS, not AVR serial commands.

## Speaker controls

Parameters go in the query string, including for POST requests. Select a speaker
with `player=<name or id>` or `pid=<id>`. Names are case-insensitive; duplicate
names require an ID. Use URL encoding for names containing spaces or punctuation.

| Endpoint | Behavior |
| --- | --- |
| `GET /players` | Discover speakers, including names and IDs. |
| `GET /groups` | List groups, members, and leader roles. |
| `GET /status` | Status of all speakers; add `player` or `pid` for one speaker. |
| `POST /play?player=Kitchen` | Resume playback or join the first active group. |
| `POST /stop?player=Kitchen` | Detach and stop a member, or stop every speaker if this is the leader. |
| `POST /pause?player=Kitchen` | Pause playback; affects the whole group if grouped. |
| `POST /next?player=Kitchen` | Next track, routed to the group leader if grouped. |
| `POST /previous?player=Kitchen` | Previous track, routed to the group leader if grouped. |
| `GET /volume?player=Kitchen` | Read this speaker's volume. |
| `POST /volume?player=Kitchen&level=25` | Set only this speaker's volume (integer 0-100). |
| `GET /mute?player=Kitchen` | Read this speaker's mute state. |
| `POST /mute?player=Kitchen&state=on` | Mute only this speaker; use `off` to unmute. |

Action endpoints also accept GET for simple HTTP integrations. POST is preferred
for mutations; request bodies are not used. Do not expose this unauthenticated
service to the public internet.

Examples:

```sh
curl 'http://127.0.0.1:8080/players'
curl -X POST 'http://127.0.0.1:8080/play?player=Kitchen'
curl -X POST 'http://127.0.0.1:8080/volume?pid=12345678&level=25'
curl 'http://127.0.0.1:8080/status?player=Kitchen'
curl -X POST 'http://127.0.0.1:8080/stop?player=Kitchen'
curl --get --data-urlencode 'player=Living Room' \
  'http://127.0.0.1:8080/status'
```

Status includes the discovered `player`, effective group playback `state`,
numeric `volume`, `mute` (`on`/`off`), `now_playing` media, and `group` (or `null`).
Without a selector, `/status` returns these objects in a `players` array.
Playback action responses include `player` and `action`, with `leader_pid` for
play, pause, next, and previous. Leader-stop responses include `stopped_pids`.
Volume and mute responses contain `player` and a `volume` or `mute` object with
the HEOS message fields (`pid` and `level` or `state`, as strings).

### Grouping rules

- Play checks live playback and group information, not locally cached state.
- If the selected speaker or its group is already playing, play is a no-op.
- Otherwise, play joins the first playing speaker/group in HEOS discovery order,
  retaining its actual leader and all existing members. If several groups are
  playing, only the first is chosen; they are not merged.
- If nothing is playing, play resumes the selected speaker's current queue/source
  (or its existing group). It does not choose a new station or URL.
- Moving a stopped member to another group first removes it from its old group.
  Moving a stopped leader dissolves its old group before joining the active one.
- Stop on a member rebuilds the group without that speaker, keeping the leader
  first, then stops the detached speaker. With one remaining speaker HEOS
  dissolves the group; that remaining speaker continues playing.
- Stop on the leader stops every member and leaves the group configured for a
  later resume. Stop on a standalone speaker affects only that speaker.

New endpoints return JSON errors: 400 for invalid parameters, 404 for an unknown
speaker, 409 for an ambiguous name, and 502 for device/protocol failures. A HEOS
command has a five-second timeout; multi-command operations can take longer.
Errors do not report success or automatically retry partially completed changes.
Check `/status` after a failure, since earlier commands may already have applied.

Group changes are serialized within one server process. Use a single process for
these controls. Other HEOS controllers, raw commands, and additional server
processes can still change devices concurrently; HEOS has no atomic group
transaction.

## Raw commands (existing interface)

The `/` endpoint remains available for HEOS and AVR commands.

Example usage (use `player/`, not `players/`, for HEOS player commands):
```
curl "http://127.0.0.1:8080?ip=192.168.200.206&port=1255&command=player/get_play_state?pid=12345678"
```

Example response:
```
{"heos": {"command": "player/get_play_state", "result": "success", "message": "pid=12345678&state=stop"}}
```

For raw commands with multiple HEOS parameters, URL-encode the entire `command`
value so its `&` characters are not treated as HTTP parameters:

```sh
curl --get --data-urlencode 'command=player/set_volume?pid=12345678&level=25' \
  'http://127.0.0.1:8080/'
curl 'http://127.0.0.1:8080/?port=23&proto=AVR&command=PW?'
```

The raw endpoint preserves its original text response and error behavior; it
does not apply the new grouping rules.

## Tests

```sh
python -m unittest discover -p 'test_*.py' -v
```

Tests use simulated devices and a local TCP server, not your actual speakers.

HEOS Cli documentation: https://rn.dmglobal.com/usmodel/HEOS_CLI_ProtocolSpecification-Version-1.17.pdf 

HEOS AVR documentation: https://assets.denon.com/documentmaster/us/avr-4308ciserialprotocol_ver510a.pdf

