"""Tests for session persistence, the unified /state endpoint, live events and the
night-action buzz counter."""
import os
import sys
import json

os.environ['PYTEST_RUNNING'] = '1'
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

import pytest
from mafia import app, rooms


@pytest.fixture(autouse=True)
def clean():
    app.config['TESTING'] = True
    rooms.clear()
    yield
    rooms.clear()


def new_client():
    return app.test_client()


def create_room(name='r1', password='pw'):
    host = new_client()
    rv = host.post('/create_room', data={'room_name': name, 'host_password': password})
    assert rv.status_code == 302
    return host


def join(name, room='r1'):
    c = new_client()
    rv = c.post(f'/room/{room}/join', data={'name': name})
    assert rv.status_code == 303, rv.data
    assert rv.headers['Location'].endswith('/play')
    return c


def state(c, room='r1'):
    rv = c.get(f'/api/rooms/{room}/state')
    assert rv.status_code == 200, rv.data
    return rv.get_json()


def setup_game(roles):
    """roles: {player_name: role}. Creates room, joins players, deals the given roles."""
    host = create_room()
    clients = {n: join(n) for n in roles}
    room = rooms['r1']
    room['assignments'] = dict(roles)
    from mafia import get_faction_for_role
    room['assignment_factions'] = {p: get_faction_for_role(r) for p, r in roles.items()}
    room['game_started'] = True
    return host, clients


# ---------------- session persistence ----------------

def test_join_redirects_to_stable_play_url_and_sets_session_cookies():
    create_room()
    c = new_client()
    rv = c.post('/room/r1/join', data={'name': 'Alice'})
    assert rv.status_code == 303 and rv.headers['Location'].endswith('/play')
    assert c.get_cookie('player_token') is not None
    assert c.get_cookie('player_name').value == 'Alice'
    page = c.get('/play')
    assert page.status_code == 200
    assert b'Alice' in page.data
    token = rooms['r1']['players'][0]['token']
    assert token.encode() in page.data  # saved to localStorage by the page


def test_returning_player_goes_straight_to_player_screen():
    create_room()
    c = join('Alice')
    # reopening the site root or the room link lands on /play
    assert c.get('/').headers['Location'].endswith('/play')
    assert c.get('/room/r1').headers['Location'].endswith('/play')
    # a restored tab of the old POST URL is handled instead of 405
    rv = c.get('/room/r1/join')
    assert rv.status_code == 302 and rv.headers['Location'].endswith('/room/r1')


def test_session_survives_with_only_the_token_cookie():
    """device_id cookie lost (e.g. different device id) but the token cookie remains."""
    create_room()
    c = join('Alice')
    c.delete_cookie('device_id')
    c.delete_cookie('player_name')
    c.delete_cookie('room_name')
    rv = c.get('/play')
    assert rv.status_code == 200 and b'Alice' in rv.data


def test_resume_from_local_storage_in_a_fresh_browser():
    create_room()
    join('Alice')
    token = rooms['r1']['players'][0]['token']

    fresh = new_client()  # no cookies at all
    assert fresh.get('/play').status_code == 302  # not recognised yet
    rv = fresh.post('/api/session/resume', data={'room': 'r1', 'token': token})
    assert rv.status_code == 200 and rv.get_json()['redirect'].endswith('/play')
    page = fresh.get('/play')
    assert page.status_code == 200 and b'Alice' in page.data
    # the resumed browser is now the player's device
    assert rooms['r1']['players'][0]['device_id'] == fresh.get_cookie('device_id').value


def test_resume_with_bad_token_fails_and_does_not_create_player():
    create_room()
    join('Alice')
    rv = new_client().post('/api/session/resume', data={'room': 'r1', 'token': 'nope'})
    assert rv.status_code == 404
    assert len(rooms['r1']['players']) == 1


def test_host_resume():
    host = create_room()
    tok = rooms['r1']['host_token']
    fresh = new_client()
    assert fresh.get('/host/r1').status_code == 302
    rv = fresh.post('/api/session/resume', data={'host_room': 'r1', 'host_token': tok})
    assert rv.status_code == 200
    assert fresh.get('/host/r1').status_code == 200


def test_duplicate_join_from_same_browser_does_not_add_second_player():
    create_room()
    c = join('Alice')
    rv = c.post('/room/r1/join', data={'name': 'Alice2'})
    assert rv.status_code == 303
    assert [p['name'] for p in rooms['r1']['players']] == ['Alice']


def test_name_taken_is_rejected():
    create_room()
    join('Alice')
    rv = new_client().post('/room/r1/join', data={'name': 'alice'})
    assert rv.status_code == 302 and 'already' in rv.headers['Location']


def test_kicked_player_loses_session():
    host = create_room()
    c = join('Alice')
    assert host.post('/api/rooms/r1/kick-player', data={'player_name': 'Alice'}, headers={'Accept': 'application/json'}).status_code == 200
    assert state(c)['me'] is None
    assert c.get('/play').status_code == 302


def test_leave_removes_player_and_clears_cookies():
    create_room()
    c = join('Alice')
    rv = c.post('/leave', data={})
    assert rv.status_code == 302
    assert rooms['r1']['players'] == []
    assert c.get('/play').status_code == 302


# ---------------- state / privacy ----------------

def test_players_only_see_their_own_role():
    host, cl = setup_game({'A': 'Mafia', 'B': 'Doctor', 'C': 'Villager'})
    sb = state(cl['B'])
    assert sb['me']['role'] == 'Doctor'
    assert 'assignments' not in sb
    # legacy endpoint no longer leaks every role either
    legacy = cl['B'].get('/api/rooms/r1/players').get_json()
    assert legacy['assignments'] == {'B': 'Doctor'}
    # debug endpoint is host-only
    assert cl['B'].get('/api/rooms/r1/debug').status_code == 403
    assert host.get('/api/rooms/r1/debug').status_code == 200
    # host sees everything
    hs = state(host)
    assert hs['is_host'] and {a['name']: a['role'] for a in hs['assignments']} == {'A': 'Mafia', 'B': 'Doctor', 'C': 'Villager'}


def test_mafia_sees_teammates():
    _, cl = setup_game({'A': 'Mafia', 'G': 'Godfather', 'C': 'Villager'})
    mates = {t['name'] for t in state(cl['A'])['me']['teammates']}
    assert mates == {'G'}
    assert state(cl['C'])['me']['teammates'] == []


def test_eliminated_player_sees_all_roles():
    host, cl = setup_game({'A': 'Mafia', 'B': 'Doctor', 'C': 'Villager', 'D': 'Villager'})
    host.post('/api/rooms/r1/kill-player', data={'player_name': 'C'})
    s = state(cl['C'])
    assert s['me']['alive'] is False and len(s['assignments']) == 4


# ---------------- night flow, pending actions, buzz ----------------

def test_pending_action_follows_night_steps_and_buzzes_everyone():
    host, cl = setup_game({'M': 'Mafia', 'D': 'Doctor', 'C': 'Cop', 'V': 'Villager', 'W': 'Villager'})
    assert host.post('/api/rooms/r1/start-game').status_code == 200
    room = rooms['r1']
    buzz0 = room.get('buzz', 0)

    s = state(cl['M'])
    assert s['phase'] == 'night' and s['night_no'] == 1
    assert s['me']['action'] == 'mafia_final'
    assert state(cl['D'])['me']['action'] is None
    assert state(cl['V'])['night_step']['label'] == 'Mafia'

    rev_before = room['rev']
    assert cl['M'].post('/api/rooms/r1/action', data={'action_type': 'mafia_final', 'target': 'V'}).get_json()['success']
    assert room['buzz'] == buzz0 + 1
    assert room['rev'] > rev_before

    # framer step auto-skipped -> cop
    assert state(cl['C'])['me']['action'] == 'cop_check'
    r = cl['C'].post('/api/rooms/r1/action', data={'action_type': 'cop_check', 'target': 'M'}).get_json()
    assert r['cop_result']['result'] == 'Mafia'
    assert room['buzz'] == buzz0 + 2
    assert state(cl['C'])['me']['report'] == {'checked': 'M', 'result': 'Mafia'}

    # doctor chooses "no one"
    assert state(cl['D'])['me']['action'] == 'doctor_save'
    assert cl['D'].post('/api/rooms/r1/action', data={'action_type': 'doctor_save', 'target': ''}).get_json()['success']
    assert room['buzz'] == buzz0 + 3

    # the doctor was the last valid night action -> the day starts on its own
    hs = state(host)
    assert hs['phase'] == 'day'
    assert hs['host']['night_complete'] is False  # only meaningful during the night

    # a late action is rejected and does not buzz
    bad = cl['D'].post('/api/rooms/r1/action', data={'action_type': 'doctor_save', 'target': 'M'})
    assert bad.status_code == 400
    assert room['buzz'] == buzz0 + 3

    # host start-day is no longer needed (and is rejected outside the night)
    assert host.post('/api/rooms/r1/start-day').status_code == 400
    assert room['buzz'] == buzz0 + 3
    s = state(cl['W'])
    assert s['phase'] == 'day' and s['last_night']['killed'] == ['V']


def test_day_starts_only_when_every_present_role_has_acted():
    host, cl = setup_game({'M': 'Mafia', 'D': 'Doctor', 'V': 'Villager', 'W': 'Villager', 'X': 'Villager'})
    host.post('/api/rooms/r1/start-game')
    room = rooms['r1']
    cl['M'].post('/api/rooms/r1/action', data={'action_type': 'mafia_final', 'target': 'V'})
    assert room['phase'] == 'night'
    rev = room['rev']
    cl['D'].post('/api/rooms/r1/action', data={'action_type': 'doctor_save', 'target': 'V'})
    assert room['phase'] == 'day' and room['rev'] > rev
    s = state(cl['X'])
    assert s['phase'] == 'day' and s['last_night']['killed'] == []


def test_host_can_still_end_the_night_early():
    host, cl = setup_game({'M': 'Mafia', 'D': 'Doctor', 'V': 'Villager', 'W': 'Villager', 'X': 'Villager'})
    host.post('/api/rooms/r1/start-game')
    cl['M'].post('/api/rooms/r1/action', data={'action_type': 'mafia_final', 'target': 'V'})
    assert host.post('/api/rooms/r1/start-day').get_json()['killed'] == ['V']
    assert rooms['r1']['phase'] == 'day'


def test_cop_skip_gives_no_report():
    host, cl = setup_game({'M': 'Mafia', 'C': 'Cop', 'V': 'Villager', 'W': 'Villager'})
    host.post('/api/rooms/r1/start-game')
    cl['M'].post('/api/rooms/r1/action', data={'action_type': 'mafia_final', 'target': ''})
    r = cl['C'].post('/api/rooms/r1/action', data={'action_type': 'cop_check', 'target': ''}).get_json()
    assert r['success'] and 'cop_result' not in r
    assert state(cl['C'])['me']['report'] is None


def test_voting_turns_and_new_night_clears_votes():
    host, cl = setup_game({'M': 'Mafia', 'V': 'Villager', 'W': 'Villager', 'X': 'Villager'})
    host.post('/api/rooms/r1/start-game')
    cl['M'].post('/api/rooms/r1/action', data={'action_type': 'mafia_final', 'target': ''})
    host.post('/api/rooms/r1/start-day')
    assert host.post('/api/rooms/r1/start-voting').status_code == 200
    voter = rooms['r1']['voting']['current_voter']
    assert state(cl[voter])['voting']['my_turn'] is True
    other = next(n for n in cl if n != voter)
    assert state(cl[other])['voting']['my_turn'] is False
    host.post('/api/rooms/r1/start-night')
    s = state(cl[other])
    assert s['night_no'] == 2 and s['voting']['active'] is False and s['voting']['log'] == []


# ---------------- roles + live events ----------------

def test_set_roles_endpoint():
    host = create_room()
    p = join('A')
    rv = host.post('/api/rooms/r1/roles/set', json={'roles': [{'name': 'Mafia', 'count': 1, 'faction': 'Mafia'}, {'name': ' ', 'count': 3}, {'name': 'Doctor', 'count': 0}]})
    assert rv.status_code == 200
    assert rooms['r1']['roles'] == [{'name': 'Mafia', 'count': 1, 'faction': 'Mafia'}]
    assert p.post('/api/rooms/r1/roles/set', json={'roles': []}).status_code == 403
    assert state(p)['roles_total'] == 1


def test_events_stream_pushes_revision():
    create_room()
    c = join('A')
    rv = c.get('/api/rooms/r1/events', buffered=False)
    assert rv.mimetype == 'text/event-stream'
    it = rv.response
    chunks = []
    for chunk in it:
        chunk = chunk.decode() if isinstance(chunk, bytes) else chunk
        chunks.append(chunk)
        if chunk.startswith('data:'):
            break
    rv.close()
    payload = json.loads(chunks[-1][5:].strip())
    assert payload['rev'] == rooms['r1']['rev'] and payload['buzz'] == 0


def test_chat_does_not_bump_revision():
    create_room()
    c = join('A')
    before = rooms['r1']['rev']
    assert c.post('/api/rooms/r1/chat', data={'message': 'hi'}).status_code == 200
    assert rooms['r1']['rev'] == before


def test_create_room_rejects_live_duplicate_but_allows_expired():
    create_room()
    rv = new_client().post('/create_room', data={'room_name': 'r1', 'host_password': ''})
    assert b'already exists' in rv.data
    rooms['r1']['last_host_activity'] = 0
    rooms['r1']['created_at'] = 0
    rv = new_client().post('/create_room', data={'room_name': 'r1', 'host_password': ''})
    assert rv.status_code == 302
