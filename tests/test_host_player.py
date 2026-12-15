"""Tests for a host who also plays in their own room (same browser), and the
spoiler-free host view."""
import os
import sys

os.environ['PYTEST_RUNNING'] = '1'
sys.path.insert(0, os.path.abspath(os.path.dirname(__file__)))
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

import pytest
from mafia import app, rooms, get_faction_for_role
from test_session_and_live import create_room, join, state  # noqa: E402


@pytest.fixture(autouse=True)
def clean():
    app.config['TESTING'] = True
    rooms.clear()
    yield
    rooms.clear()


def host_plays(name='Hana'):
    host = create_room()
    rv = host.post('/api/rooms/r1/host-join', data={'name': name})
    assert rv.status_code == 200, rv.data
    return host


def deal(roles):
    """roles: {player: role} - deal fixed roles (like setup_game) instead of random ones."""
    room = rooms['r1']
    room['assignments'] = dict(roles)
    room['assignment_factions'] = {p: get_faction_for_role(r) for p, r in roles.items()}
    room['game_started'] = True
    room['host_spoilers'] = False


def test_host_join_makes_the_same_browser_a_player():
    host = host_plays()
    room = rooms['r1']
    assert [p['name'] for p in room['players']] == ['Hana']
    assert room['host_player'] == 'Hana'
    s = state(host)
    assert s['is_host'] is True
    assert s['me']['name'] == 'Hana'
    assert s['host']['host_player'] == 'Hana'
    # the player screen works in the same browser
    assert host.get('/play').status_code == 200
    # home sends the host to their player screen
    assert host.get('/').headers['Location'].endswith('/play')


def test_host_join_validation():
    host = create_room()
    other = join('Ann')
    assert other.post('/api/rooms/r1/host-join', data={'name': 'X'}).status_code == 403
    assert host.post('/api/rooms/r1/host-join', data={'name': '  '}).status_code == 400
    assert host.post('/api/rooms/r1/host-join', data={'name': 'ann'}).get_json()['error'].startswith('"ann" is already taken')
    assert host.post('/api/rooms/r1/host-join', data={'name': 'Moderator'}).status_code == 400
    assert host.post('/api/rooms/r1/host-join', data={'name': 'Hana'}).status_code == 200
    # joining again from the same browser just keeps the existing player
    d = host.post('/api/rooms/r1/host-join', data={'name': 'Other'}).get_json()
    assert d['name'] == 'Hana' and len(rooms['r1']['players']) == 2


def test_host_cannot_join_mid_game():
    host = create_room()
    join('Ann')
    deal({'Ann': 'Villager'})
    rv = host.post('/api/rooms/r1/host-join', data={'name': 'Hana'})
    assert rv.status_code == 400 and 'in progress' in rv.get_json()['error']


def test_playing_host_gets_a_spoiler_free_view():
    host = host_plays()
    cl = {n: join(n) for n in ('M', 'D', 'V', 'W')}
    deal({'Hana': 'Villager', 'M': 'Mafia', 'D': 'Doctor', 'V': 'Villager', 'W': 'Villager'})
    host.post('/api/rooms/r1/start-game')
    cl['M'].post('/api/rooms/r1/action', data={'action_type': 'mafia_final', 'target': 'V'})

    s = state(host)
    assert s['host']['spoiler_free'] is True
    assert 'assignments' not in s                      # nobody else's role
    assert s['me']['role'] == 'Villager'               # but their own, as a player
    steps = {x['name']: x for x in s['host']['night_steps']}
    assert steps['mafia']['done'] is True               # progress is still visible...
    assert steps['mafia']['choice'] is None and steps['mafia']['actor'] is None  # ...choices are not
    assert steps['doctor']['current'] is True and steps['doctor']['actor'] is None
    assert s['host']['mafia_chooser'] is None


def test_non_playing_host_still_sees_everything():
    host = create_room()
    cl = {n: join(n) for n in ('M', 'D', 'V', 'W')}
    deal({'M': 'Mafia', 'D': 'Doctor', 'V': 'Villager', 'W': 'Villager'})
    host.post('/api/rooms/r1/start-game')
    cl['M'].post('/api/rooms/r1/action', data={'action_type': 'mafia_final', 'target': 'V'})
    s = state(host)
    assert s['host']['spoiler_free'] is False and len(s['assignments']) == 4
    assert {x['name']: x for x in s['host']['night_steps']}['mafia']['choice'] == 'V'


def test_host_can_reveal_and_hide_roles_and_a_new_deal_hides_them_again():
    host = host_plays()
    cl = {n: join(n) for n in ('M', 'V', 'W')}
    deal({'Hana': 'Villager', 'M': 'Mafia', 'V': 'Villager', 'W': 'Villager'})
    assert 'assignments' not in state(host)
    assert cl['M'].post('/api/rooms/r1/host-spoilers', data={'show': '1'}).status_code == 403

    host.post('/api/rooms/r1/host-spoilers', data={'show': '1'})
    s = state(host)
    assert s['host']['spoilers_on'] is True and len(s['assignments']) == 4
    host.post('/api/rooms/r1/host-spoilers', data={'show': '0'})
    assert 'assignments' not in state(host)

    host.post('/api/rooms/r1/host-spoilers', data={'show': '1'})
    host.post('/api/rooms/r1/restart')
    rooms['r1']['roles'] = [{'name': 'Mafia', 'count': 1, 'faction': 'Mafia'}, {'name': 'Villager', 'count': 3, 'faction': 'Villagers'}]
    assert host.post('/api/rooms/r1/assign').status_code == 200
    s = state(host)
    assert s['host']['spoiler_free'] is True and 'assignments' not in s


def test_eliminated_host_player_sees_all_roles():
    host = host_plays()
    for n in ('M', 'V', 'W', 'X'):
        join(n)
    deal({'Hana': 'Villager', 'M': 'Mafia', 'V': 'Villager', 'W': 'Villager', 'X': 'Villager'})
    rooms['r1']['eliminated_players'] = ['Hana']
    s = state(host)
    assert s['host']['spoiler_free'] is False and len(s['assignments']) == 5


def test_host_plays_their_night_action_and_runs_the_game():
    host = host_plays()
    cl = {n: join(n) for n in ('M', 'V', 'W', 'X')}
    deal({'Hana': 'Doctor', 'M': 'Mafia', 'V': 'Villager', 'W': 'Villager', 'X': 'Villager'})
    assert host.post('/api/rooms/r1/start-game').status_code == 200
    cl['M'].post('/api/rooms/r1/action', data={'action_type': 'mafia_final', 'target': 'V'})
    assert state(host)['me']['action'] == 'doctor_save'
    # the host acts as the Doctor from the same browser -> last action -> day starts
    r = host.post('/api/rooms/r1/action', data={'action_type': 'doctor_save', 'target': 'V'})
    assert r.get_json()['success'] is True
    s = state(host)
    assert s['phase'] == 'day' and s['last_night']['killed'] == []
    # and keeps hosting: voting, next night
    assert host.post('/api/rooms/r1/start-voting').status_code == 200
    assert host.post('/api/rooms/r1/start-night').status_code == 200


def test_stop_playing_returns_to_a_full_host_view():
    host = host_plays()
    assert host.post('/api/rooms/r1/kick-player', data={'player_name': 'Hana'},
                     headers={'Accept': 'application/json'}).status_code == 200
    s = state(host)
    assert s['host']['host_player'] is None and s['me'] is None
    # can join again in the lobby
    assert host.post('/api/rooms/r1/host-join', data={'name': 'Hana'}).status_code == 200
