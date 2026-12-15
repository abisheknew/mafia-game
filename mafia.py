
import os
import json
import time
from flask import Flask, request, jsonify, redirect, url_for, render_template, make_response, session, Response, g
from threading import Lock
from flask import send_from_directory

app = Flask(__name__)
app.secret_key = os.environ.get('SECRET_KEY', 'your-secret-key-change-this-in-production')

# Admin credentials (simple site-admin logic)
ADMIN_USERNAME = os.environ.get('ADMIN_USERNAME', 'abisheknew')
ADMIN_PASSWORD = os.environ.get('ADMIN_PASSWORD', 'Treadstone1&')

# In-memory store (resets when the server restarts)
# rooms: map room_name -> {
#   host_password, player_password, host_token, created_at,
#   players: [{name, session_id}], roles: [{name,count}], assignments: {player: role}, game_started
# }
rooms = {}
roles_data = {}
factions_map = {}
lock = Lock()

# Room lifetime (seconds) - Extended to 4 hours
ROOM_TTL = int(os.environ.get('ROOM_TTL_SECONDS', 4 * 60 * 60))  # default 4 hours (14400 seconds)

# Cookie lifetime - Set to match room lifetime for consistency
COOKIE_TTL = ROOM_TTL  # 4 hours

def load_roles_data():
    """Load a merged roles.json file containing description and faction for each role.
    Populates roles_data and a quick lookup factions_map (lowercased keys).
    """
    global roles_data, factions_map
    try:
        with open('roles.json', 'r', encoding='utf-8') as f:
            roles_data = json.load(f)
        print(f"Loaded {len(roles_data)} roles from roles.json")
    except FileNotFoundError:
        print("Warning: roles.json not found. Role data will be empty.")
        roles_data = {}
    except json.JSONDecodeError as e:
        print(f"Error parsing roles.json: {e}")
        roles_data = {}

    # Build factions_map from roles_data for quick lookup (normalize keys)
    factions_map = {}
    for name, info in roles_data.items():
        if isinstance(info, dict):
            faction = info.get('faction') or ''
            factions_map[name.lower()] = faction

# Get role description (case insensitive)
def get_role_description(role_name):
    if not role_name:
        return "No role assigned yet."
    # exact match in roles_data (case sensitive first)
    if role_name in roles_data and isinstance(roles_data[role_name], dict):
        return roles_data[role_name].get('description', '')

    # case-insensitive search
    rn = role_name.lower()
    for k, v in roles_data.items():
        if k.lower() == rn and isinstance(v, dict):
            return v.get('description', '')

    return f"You are a {role_name}. No specific description available for this role."

# Add this helper function after the imports
def get_device_id():
    # Cache device id for the duration of this request to ensure consistency
    if getattr(g, 'device_id', None):
        return g.device_id

    # Prefer an existing cookie if provided
    device_id = request.cookies.get('device_id')
    if device_id:
        g.device_id = device_id
        return device_id

    # No cookie -> generate a secure random device id for this visitor and cache it
    # This avoids deterministic collisions for different users behind the same NAT/UA
    import secrets
    new_id = secrets.token_urlsafe(16)
    g.device_id = new_id
    return new_id

# Helper function to ensure device cookie is always set
def make_response_with_device_cookie(template_or_redirect, **kwargs):
    device_id = get_device_id()

    if hasattr(template_or_redirect, 'status_code'):  # It's already a response object
        resp = template_or_redirect
    elif template_or_redirect.startswith('http') or template_or_redirect.startswith('/'):  # It's a redirect
        resp = make_response(redirect(template_or_redirect))
    else:  # It's a template name
        resp = make_response(render_template(template_or_redirect, **kwargs))

    resp.set_cookie('device_id', device_id, max_age=SESSION_COOKIE_TTL, samesite='Lax')
    return resp


# ----------------- Player session persistence -----------------
# Player cookies outlive a single browser session so that a player who closes the
# browser and reopens it lands straight back on their player screen. The room's own
# TTL still decides whether the session is valid; cookies for a deleted room are
# simply cleared on the next visit.
SESSION_COOKIE_TTL = int(os.environ.get('SESSION_COOKIE_TTL_SECONDS', 7 * 24 * 60 * 60))


def _ensure_player_token(player):
    """Every player gets a random secret used to resume the session from another
    browser tab/window (stored in a cookie and in the browser's localStorage)."""
    if not player.get('token'):
        import secrets
        player['token'] = secrets.token_urlsafe(16)
    return player['token']


def set_player_cookies(resp, room_name, player):
    opts = dict(max_age=SESSION_COOKIE_TTL, samesite='Lax')
    resp.set_cookie('player_name', player['name'], **opts)
    resp.set_cookie('room_name', room_name, **opts)
    resp.set_cookie('player_token', _ensure_player_token(player), **opts)
    resp.set_cookie('device_id', get_device_id(), **opts)
    return resp


def clear_player_cookies(resp):
    for c in ('player_name', 'room_name', 'player_token'):
        resp.set_cookie(c, '', expires=0)
    return resp


def _find_player_session():
    """Identify the requesting player across all rooms.
    Order: player_token cookie, then the device_id cookie (+ room/name cookies).
    Returns (room_name, room, player_dict) or (None, None, None)."""
    token = request.cookies.get('player_token')
    cookie_room = request.cookies.get('room_name')
    cookie_name = request.cookies.get('player_name')
    device_id = get_device_id()
    with lock:
        # 1) token in the cookie room, then anywhere
        if token:
            ordered = ([cookie_room] if cookie_room in rooms else []) + [r for r in rooms if r != cookie_room]
            for rn in ordered:
                room = rooms.get(rn)
                if not room or _room_expired(room):
                    continue
                for p in room.get('players', []):
                    if p.get('token') and p.get('token') == token:
                        return rn, room, p
        # 2) device id in the cookie room (prefer matching name)
        if cookie_room in rooms and not _room_expired(rooms[cookie_room]):
            room = rooms[cookie_room]
            match = [p for p in room.get('players', []) if p.get('device_id') == device_id]
            if match:
                p = next((x for x in match if x['name'] == cookie_name), match[0])
                return cookie_room, room, p
        # 3) device id anywhere
        for rn, room in rooms.items():
            if _room_expired(room):
                continue
            for p in room.get('players', []):
                if p.get('device_id') == device_id:
                    return rn, room, p
    return None, None, None


def _host_session():
    """Return the room name the requester is hosting (valid host cookies), else None."""
    host_token = request.cookies.get('host_token')
    host_room = request.cookies.get('host_room')
    if not host_token or not host_room:
        return None
    with lock:
        room = rooms.get(host_room)
        if room and not _room_expired(room) and room.get('host_token') == host_token:
            return host_room
    return None


def _is_host(room_name, room):
    host_token = request.cookies.get('host_token')
    host_room = request.cookies.get('host_room')
    return bool(host_token and host_room == room_name and host_token == room.get('host_token'))


# ----------------- Host who is also a player -----------------
# The host can join their own room as a player from the host dashboard (same browser /
# installed app). While they play, the host views are "spoiler-free": the server sends the
# host only what any player could see (no other players' roles, no night choices or actors,
# no spectator chat) unless the host explicitly chooses to reveal roles. Like any player,
# everything is revealed once the host-player is eliminated or the game is over.

def _host_player(room):
    """Name of the player the host is playing as, if they are still in the room."""
    name = room.get('host_player')
    if name and any(p['name'] == name for p in room.get('players', [])):
        return name
    return None


def _host_spoiler_free(room):
    hp = _host_player(room)
    if not hp or room.get('host_spoilers') or room.get('game_over'):
        return False
    if room.get('game_started') and hp in room.get('eliminated_players', []):
        return False
    return True

# Load descriptions on startup
load_roles_data()

# ----------------- Host push notifications (Web Push) -----------------
# The host can install the site to the Home Screen and allow notifications. Each time a
# player completes a night action the server sends a Web Push to the host's devices, so
# the host's phone buzzes even when it is locked or showing another app (e.g. a player
# session open in Chrome). Players are never sent pushes.
try:
    from pywebpush import webpush, WebPushException
    from py_vapid import Vapid02  # RFC 8292 "vapid t=..., k=..." header (required by Apple)
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives import serialization
    import base64, hashlib, hmac, threading
    _PUSH_LIBS = True
except Exception:  # pragma: no cover - push is optional
    _PUSH_LIBS = False

_vapid = None
_vapid_public_b64 = None


def _init_vapid():
    """Load the VAPID key from VAPID_PRIVATE_KEY (PEM or base64url raw scalar), else derive a
    stable one from SECRET_KEY so subscriptions survive restarts without extra config."""
    global _vapid, _vapid_public_b64
    if not _PUSH_LIBS:
        return
    try:
        raw = (os.environ.get('VAPID_PRIVATE_KEY') or '').strip()
        if raw.startswith('-----BEGIN'):
            key = serialization.load_pem_private_key(raw.replace('\\n', '\n').encode(), password=None)
        else:
            if raw:
                num = int.from_bytes(base64.urlsafe_b64decode(raw + '=' * (-len(raw) % 4)), 'big')
            else:
                digest = hmac.new(app.secret_key.encode(), b'mafia-vapid-key-v1', hashlib.sha256).digest()
                # P-256 order is just under 2**256; reduce into [1, n-1]
                n = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551
                num = int.from_bytes(digest, 'big') % (n - 1) + 1
            key = ec.derive_private_key(num, ec.SECP256R1())
        _vapid = Vapid02(private_key=key)
        pub = key.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
        _vapid_public_b64 = base64.urlsafe_b64encode(pub).decode().rstrip('=')
    except Exception as e:
        print(f"Web Push disabled: could not load VAPID key ({e})")
        _vapid = None


_init_vapid()


def _push_enabled():
    return _vapid is not None


def _send_host_push(room_name, room, payload):
    """Send payload to every push subscription the room's host registered. Must be called
    with `lock` held; the network work happens on a background thread."""
    if not _push_enabled():
        return
    subs = list((room.get('push_subs') or {}).values())
    if not subs:
        return
    data = json.dumps(payload)

    def worker():
        for entry in subs:
            try:
                webpush(
                    subscription_info=entry['sub'],
                    data=data,
                    vapid_private_key=_vapid,
                    vapid_claims={'sub': entry.get('subject') or 'mailto:host@mafia.invalid'},
                    ttl=120,
                    headers={'Urgency': 'high'},
                    timeout=10,
                )
            except WebPushException as e:
                status = getattr(getattr(e, 'response', None), 'status_code', None)
                if status in (404, 410):  # subscription expired / revoked
                    with lock:
                        r = rooms.get(room_name)
                        if r:
                            (r.get('push_subs') or {}).pop(entry['sub'].get('endpoint'), None)
                else:
                    print(f"Web Push to host of {room_name!r} failed: {e}")
            except Exception as e:
                print(f"Web Push to host of {room_name!r} failed: {e}")

    threading.Thread(target=worker, daemon=True).start()


def _day_push_payload(room_name, room, action_type, result):
    """Notification for the host when the last night action automatically started the day."""
    done_step = next((s['name'] for s in NIGHT_SEQUENCE if action_type in s['actions']), '')
    done_label = STEP_LABELS.get(done_step, 'The last role')
    killed = result.get('killed') or []
    if killed:
        news = ', '.join(killed) + (' was' if len(killed) == 1 else ' were') + ' killed.'
    else:
        news = 'No one died.'
    if result.get('muted'):
        news += f" {result['muted']} is muted."
    if result.get('phase') == 'finished':
        winner = {'mafia': 'Mafia win', 'villagers': 'Villagers win'}.get(result.get('winner'), 'it\u2019s over')
        title = f'\u2600 Game over - {winner}'
    else:
        title = '\u2600 Day has started'
    return {
        'title': title,
        'body': f'{done_label} finished. {news} Wake the town.',
        'url': url_for('host_dashboard', room_name=room_name),
        'tag': f'day-{room_name}-{room.get("buzz", 0)}',
    }


def _night_push_payload(room_name, room, action_type):
    """Notification text for the host after `action_type` was completed."""
    done_step = next((s['name'] for s in NIGHT_SEQUENCE if action_type in s['actions']), '')
    done_label = STEP_LABELS.get(done_step, 'A player')
    steps = _night_steps_overview(room)
    remaining = [s for s in steps if s['present'] and not s['done']]
    if remaining:
        body = f"Next: {remaining[0]['label']}"
    else:
        body = 'All night actions are done - wake the town.'
    return {
        'title': f'\u2713 {done_label} is done',
        'body': body,
        'url': url_for('host_dashboard', room_name=room_name),
        'tag': f'night-{room_name}-{room.get("buzz", 0)}',
    }



def get_faction_for_role(role_name):
    if not role_name:
        return ''
    # check explicit mapping first
    r = role_name.strip().lower()
    if r in factions_map:
        return factions_map[r]
    # try partial match tokens
    for key, val in factions_map.items():
        if key in r:
            return val
    return ''

# ----------------- Routes -----------------
@app.route("/", methods=["GET"])
def home():
    error = request.args.get("error", "")
    # A returning player goes straight back to their player screen.
    room_name, room, player = _find_player_session()
    if player:
        return redirect(url_for('play'))

    resp = make_response_with_device_cookie('home.html', error=error, host_room=_host_session())
    # stale player cookies (room expired / player removed) are cleared
    if request.cookies.get('player_name') or request.cookies.get('player_token'):
        clear_player_cookies(resp)
    return resp


@app.route('/play', methods=['GET'])
def play():
    """Canonical player screen. Lobby, role, night actions and spectator view are all
    rendered client-side from /api/rooms/<room>/state, so this URL never changes during
    a game and is safe to reload or restore after the browser was closed."""
    room_name, room, player = _find_player_session()
    if not player:
        resp = make_response(redirect(url_for('home')))
        return clear_player_cookies(resp)
    with lock:
        # re-bind this device to the player (e.g. resumed from another browser)
        player['device_id'] = get_device_id()
        token = _ensure_player_token(player)
    resp = make_response(render_template('player.html', name=player['name'], room_name=room_name, player_token=token))
    resp.headers['Cache-Control'] = 'no-store'
    return set_player_cookies(resp, room_name, player)


@app.route('/api/session/resume', methods=['POST'])
def api_session_resume():
    """Restore a player (room + token) or host (host_room + host_token) session from
    values the browser kept in localStorage. Used when cookies were lost."""
    room_name = (request.form.get('room') or '').strip()
    token = (request.form.get('token') or '').strip()
    host_room = (request.form.get('host_room') or '').strip()
    host_token = (request.form.get('host_token') or '').strip()

    if host_room and host_token:
        with lock:
            room = rooms.get(host_room)
            ok = bool(room and not _room_expired(room) and room.get('host_token') == host_token)
        if not ok:
            return jsonify({'error': 'Host session expired'}), 404
        resp = make_response(jsonify({'success': True, 'redirect': url_for('host_dashboard', room_name=host_room)}))
        resp.set_cookie('host_token', host_token, max_age=COOKIE_TTL, samesite='Lax')
        resp.set_cookie('host_room', host_room, max_age=COOKIE_TTL, samesite='Lax')
        return resp

    if not room_name or not token:
        return jsonify({'error': 'room and token are required'}), 400
    with lock:
        room = rooms.get(room_name)
        player = None
        if room and not _room_expired(room):
            player = next((p for p in room.get('players', []) if p.get('token') == token), None)
        if player:
            player['device_id'] = get_device_id()
    if not player:
        resp = make_response(jsonify({'error': 'Session expired'}), 404)
        return clear_player_cookies(resp)
    resp = make_response(jsonify({'success': True, 'redirect': url_for('play')}))
    return set_player_cookies(resp, room_name, player)


def _room_expired(room):
    import time
    # Prefer last_host_activity (activity-based TTL). Fall back to created_at for older rooms.
    last = room.get('last_host_activity') or room.get('created_at', 0)
    return (time.time() - last) > ROOM_TTL


def get_room_or_404(room_name):
    with lock:
        room = rooms.get(room_name)
        if not room:
            return None
        if _room_expired(room):
            # destroy room
            rooms.pop(room_name, None)
            return None
        return room


def find_player_room_by_device(device_id):
    """Search all rooms for a player matching device_id.
    Returns (room_name, player_name) or (None, None) if not found.
    """
    with lock:
        for rn, room in rooms.items():
            # skip expired rooms
            if _room_expired(room):
                continue
            for p in room.get('players', []):
                if p.get('device_id') == device_id:
                    return rn, p.get('name')
    return None, None


def _bump_rev(room):
    """Mark the room state as changed so live clients refresh. Caller may hold lock."""
    room['rev'] = room.get('rev', 0) + 1


# Requests whose success should NOT make every client refetch game state
_NO_REV_ENDPOINTS = {'api_room_chat', 'api_session_resume', 'api_push_subscribe', 'api_push_test'}


@app.after_request
def bump_room_revision(response):
    """Any successful state-changing request against a room bumps its revision, which the
    /events stream pushes to every connected phone. A successful night action by a player
    also bumps the room's `buzz` counter (the host's screen alerts) and sends a
    Web Push to the host's subscribed devices."""
    try:
        if request.method in ('POST', 'PUT', 'DELETE') and response.status_code < 400:
            if request.endpoint in _NO_REV_ENDPOINTS:
                return response
            rn = (request.view_args or {}).get('room_name')
            if rn:
                with lock:
                    room = rooms.get(rn)
                    if room is not None:
                        _bump_rev(room)
                        if request.endpoint == 'api_night_action':
                            body = response.get_json(silent=True) or {}
                            if body.get('success'):
                                room['buzz'] = room.get('buzz', 0) + 1
                                action_type = request.form.get('action_type', '')
                                if _night_complete(room):
                                    # every valid night action is in -> start the day automatically
                                    result = _start_day(room)
                                    _bump_rev(room)
                                    _send_host_push(rn, room, _day_push_payload(rn, room, action_type, result))
                                else:
                                    _send_host_push(rn, room, _night_push_payload(rn, room, action_type))
    except Exception:
        pass
    return response


def _assign_chat_color_for_player(room, player_name):
    """Ensure a color is assigned for player_name in room. Thread-safe caller should hold lock."""
    if 'chat_colors' not in room:
        room['chat_colors'] = {}
    if player_name in room['chat_colors']:
        return room['chat_colors'][player_name]

    hue = None
    if room.get('chat_palette') and len(room.get('chat_palette')):
        hue = room['chat_palette'].pop(0)
    if hue is None:
        h = 0
        for ch in player_name:
            h = (h * 31 + ord(ch)) % 360
        hue = h
    col = f'hsl({hue},85%,45%)'
    room['chat_colors'][player_name] = col
    return col

@app.route("/create_room", methods=["GET", "POST"])
def create_room():
    # Host creates a room with a host password
    if request.method == 'GET':
        return render_template('create_room.html')

    room_name = ' '.join(request.form.get('room_name', '').replace('/', ' ').split())[:30]
    host_password = request.form.get('host_password', '').strip()

    if not room_name:
        return render_template('create_room.html', error='Please choose a room name')

    import secrets
    host_token = secrets.token_urlsafe(16)
    # prepare a shuffled high-contrast palette for chat colors
    PALETTE_SIZE = 24
    base_hues = [int(i * (360 / PALETTE_SIZE)) for i in range(PALETTE_SIZE)]
    rnd = secrets.SystemRandom()
    rnd.shuffle(base_hues)

    with lock:
        existing = rooms.get(room_name)
        if existing and not _room_expired(existing):
            return render_template('create_room.html', error=f'A room called "{room_name}" already exists. Pick another name, or use "Log back in as host".', room_name=room_name)

        rooms[room_name] = {
            'host_password': host_password,
            'player_password': None,
            'host_token': host_token,
            'created_at': time.time(),
            # track last activity by the host to implement activity-based TTL
            'last_host_activity': time.time(),
            'players': [],
            'roles': [],
            'assignments': {},
            'game_started': False,
            'eliminated_players': [],
            'interactive_mode': True,
            'rev': 0,
            'buzz': 0,
            # chat internals
            'chat': [],
            'chat_next_id': 1,
            'chat_colors': {},
            # a shuffled palette of high-contrast hues to assign per-sender
            'chat_palette': base_hues[:],  # pop from this when assigning new senders
            'chat_palette_orig': base_hues[:]
        }

    # Set host cookie to allow host access (4 hours)
    resp = make_response(redirect(url_for('host_dashboard', room_name=room_name)))
    resp.set_cookie('host_token', host_token, max_age=COOKIE_TTL, samesite='Lax')
    resp.set_cookie('host_room', room_name, max_age=COOKIE_TTL, samesite='Lax')
    return resp


@app.route('/host_login', methods=['GET', 'POST'])
def host_login():
    if request.method == 'GET':
        return render_template('host_login.html')

    room_name = request.form.get('room_name', '').strip()
    host_password = request.form.get('host_password', '').strip()

    if not room_name:
        return render_template('host_login.html', error='Room name is required')

    with lock:
        room = rooms.get(room_name)
        if not room or _room_expired(room):
            return render_template('host_login.html', error='Room not found or expired')
        if room.get('host_password') != host_password:
            return render_template('host_login.html', error='Incorrect password')

        # Issue host token
        host_token = room.get('host_token')

    resp = make_response(redirect(url_for('host_dashboard', room_name=room_name)))
    resp.set_cookie('host_token', host_token, max_age=COOKIE_TTL, samesite='Lax')
    resp.set_cookie('host_room', room_name, max_age=COOKIE_TTL, samesite='Lax')
    return resp


@app.route('/host/<room_name>', methods=['GET'])
def host_dashboard(room_name):
    room = get_room_or_404(room_name)
    if not room:
        return 'Room not found or expired', 404

    # Validate host token cookie
    host_token = request.cookies.get('host_token')
    host_room = request.cookies.get('host_room')
    if not host_token or host_room != room_name or host_token != room.get('host_token'):
        # Redirect to host login
        return redirect(url_for('host_login'))

    resp = make_response(render_template('host.html', room_name=room_name, host_token=host_token))
    resp.headers['Cache-Control'] = 'no-store'
    return resp


@app.route('/admin_login', methods=['GET', 'POST'])
def admin_login():
    """Simple admin login using configured credentials. Sets session['is_admin']=True on success."""
    if request.method == 'GET':
        return render_template('admin_login.html')

    # POST
    try:
        username = request.form.get('username', '').strip()
        password = request.form.get('password', '')

        if username == ADMIN_USERNAME and password == ADMIN_PASSWORD:
            session['is_admin'] = True
            # Redirect to admin dashboard
            return redirect(url_for('admin_dashboard'))

        return render_template('admin_login.html', error='Invalid credentials')
    except Exception as e:
        import traceback
        print('[ADMIN_LOGIN_ERROR] Exception during admin login:')
        traceback.print_exc()
        return render_template('admin_login.html', error='Internal server error (check server logs)')


@app.route('/admin', methods=['GET'])
def admin_dashboard():
    """Admin dashboard showing all open (non-expired) rooms and players in each room.
    Protected by session flag set by /admin_login.
    """
    if not session.get('is_admin'):
        return redirect(url_for('admin_login'))

    try:
        # Build a snapshot of current non-expired rooms
        snapshot = {}
        with lock:
            for rn, room in list(rooms.items()):
                if _room_expired(room):
                    continue
                # include lightweight details
                snapshot[rn] = {
                    'created_at': room.get('created_at'),
                    'player_password_set': room.get('player_password') is not None,
                    'game_started': room.get('game_started', False),
                    'players': [p.get('name') for p in room.get('players', [])],
                    'eliminated_players': list(room.get('eliminated_players', []))
                }

        return render_template('admin.html', rooms=snapshot)
    except Exception:
        import traceback
        print('[ADMIN_DASH_ERROR] Exception while rendering admin dashboard:')
        traceback.print_exc()
        # Fail gracefully: render login with an error to avoid exposing 500
        return render_template('admin_login.html', error='Unable to load admin dashboard (check server logs)')


@app.route('/admin_logout', methods=['POST'])
def admin_logout():
    session.pop('is_admin', None)
    return redirect(url_for('home'))


def _is_admin_request():
    """Return True if the current request is performed by an authenticated admin session."""
    try:
        return bool(session.get('is_admin'))
    except Exception:
        return False


@app.route('/api/admin/rooms', methods=['GET'])
def api_admin_rooms():
    """Return JSON snapshot of open (non-expired) rooms. Admin-only."""
    if not _is_admin_request():
        return jsonify({'error': 'Unauthorized'}), 403

    snapshot = {}
    with lock:
        for rn, room in list(rooms.items()):
            if _room_expired(room):
                continue
            snapshot[rn] = {
                'created_at': room.get('created_at'),
                'player_password_set': room.get('player_password') is not None,
                'game_started': room.get('game_started', False),
                'players': [p.get('name') for p in room.get('players', [])],
                'eliminated_players': list(room.get('eliminated_players', []))
            }

    return jsonify({'rooms': snapshot})


@app.route('/api/admin/rooms/<room_name>/close', methods=['POST'])
def api_admin_close_room(room_name):
    """Allow admin to close (delete) a room. Also allowed for the host via host_token as before."""
    room = get_room_or_404(room_name)
    if not room:
        return jsonify({'error': 'Room not found or expired'}), 404

    # Allow host (existing behavior) or admin session
    host_token = request.cookies.get('host_token')
    host_room = request.cookies.get('host_room')
    if not _is_admin_request() and (not host_token or host_room != room_name or host_token != room.get('host_token')):
        return jsonify({'error': 'Unauthorized'}), 403

    with lock:
        rooms.pop(room_name, None)

    # If the request likely came from a browser form (Accepts HTML), redirect back to admin UI.
    accept = request.headers.get('Accept', '')
    wants_html = ('text/html' in accept) or ('application/json' not in accept)
    if wants_html:
        return redirect(url_for('admin_dashboard'))

    return jsonify({'success': True})


@app.route('/api/admin/rooms/<room_name>/kick', methods=['POST'])
def api_admin_kick_player(room_name):
    """Allow admin to kick a player from a room.
    Accepts form param 'player_name'."""
    room = get_room_or_404(room_name)
    if not room:
        return jsonify({'error': 'Room not found or expired'}), 404

    # Allow host (existing behavior) or admin session
    host_token = request.cookies.get('host_token')
    host_room = request.cookies.get('host_room')
    if not _is_admin_request() and (not host_token or host_room != room_name or host_token != room.get('host_token')):
        return jsonify({'error': 'Unauthorized'}), 403

    player_name = request.form.get('player_name', '').strip()
    if not player_name:
        return jsonify({'error': 'Player name is required'}), 400

    with lock:
        if 'players' not in room:
            room['players'] = []

        before = len(room['players'])
        room['players'][:] = [p for p in room['players'] if p['name'] != player_name]
        after = len(room['players'])

        if before == after:
            return jsonify({'error': 'Player not found in room'}), 404

        room['assignments'].pop(player_name, None)
        if 'eliminated_players' in room and player_name in room['eliminated_players']:
            room['eliminated_players'].remove(player_name)
        if 'chat_colors' in room and player_name in room['chat_colors']:
            room['chat_colors'].pop(player_name, None)

        # Notify via chat stream so connected clients can react (optional)
        try:
            import time
            if 'chat' not in room:
                room['chat'] = []
            mid = room.get('chat_next_id', 1)
            room['chat_next_id'] = mid + 1
            kick_msg = {
                'id': mid,
                'sender': 'SYSTEM',
                'text': f'Player {player_name} was kicked by admin',
                'ts': int(time.time()),
                'type': 'kick',
                'target': player_name,
                'color': 'hsl(0,0%,50%)'
            }
            room.setdefault('chat', []).append(kick_msg)
            if len(room['chat']) > 1000:
                room['chat'] = room['chat'][-1000:]
        except Exception:
            pass

    return jsonify({'success': True, 'message': f'{player_name} has been kicked from the room'})


@app.route('/room/<room_name>', methods=['GET'])
def join_page(room_name):
    # Already a player (in this or another active room)? Go straight to the player screen.
    _, _, existing = _find_player_session()
    if existing:
        return redirect(url_for('play'))

    room = get_room_or_404(room_name)
    if not room:
        return make_response_with_device_cookie('home.html', error=f'Room "{room_name}" was not found or has expired', host_room=_host_session()), 404

    with lock:
        password_required = room.get('player_password') is not None
        game_started = bool(room.get('game_started'))

    error = request.args.get('error', '')
    return make_response_with_device_cookie('join.html',
                                          room_name=room_name,
                                          error=error,
                                          game_started=game_started,
                                          password_required=password_required)


@app.after_request
def refresh_host_activity(response):
    """If a request includes valid host cookies for an existing room, refresh the
    room's last_host_activity timestamp and extend host cookies so that the room
    TTL is activity-based (ROOM_TTL since last host activity).
    """
    try:
        host_token = request.cookies.get('host_token')
        host_room = request.cookies.get('host_room')
        if host_token and host_room:
            with lock:
                room = rooms.get(host_room)
                if room and room.get('host_token') == host_token:
                    # update last activity
                    room['last_host_activity'] = time.time()
                    # refresh host cookies to give the host a full COOKIE_TTL from now
                    response.set_cookie('host_token', host_token, max_age=COOKIE_TTL)
                    response.set_cookie('host_room', host_room, max_age=COOKIE_TTL)
    except Exception:
        # never block response on refresh errors
        pass
    return response


@app.route('/enter', methods=['GET'])
def enter_room():
    # simple helper page to enter a room name
    return render_template('enter_room.html')
    


@app.route('/api/rooms/<room_name>/close', methods=['POST'])
def api_close_room(room_name):
    """Host-only: close (delete) the room so it can be recreated with same name.
    Clears host cookies in the response.
    """
    room = get_room_or_404(room_name)
    if not room:
        return jsonify({'error': 'Room not found or expired'}), 404

    host_token = request.cookies.get('host_token')
    host_room = request.cookies.get('host_room')
    if not host_token or host_room != room_name or host_token != room.get('host_token'):
        return jsonify({'error': 'Unauthorized'}), 403

    with lock:
        # delete the room
        rooms.pop(room_name, None)

    # Clear host cookies so host view is revoked
    resp = make_response(jsonify({'success': True}))
    resp.set_cookie('host_token', '', expires=0)
    resp.set_cookie('host_room', '', expires=0)
    return resp


@app.route('/room/<room_name>/join', methods=['GET'])
def join_room_get(room_name):
    # Browsers restoring an old tab may re-request the POST URL with GET.
    return redirect(url_for('join_page', room_name=room_name))


@app.route('/room/<room_name>/join', methods=['POST'])
def join_room(room_name):
    room = get_room_or_404(room_name)
    if not room:
        return redirect(url_for('home', error='Room not found or expired'))

    name = ' '.join(request.form.get('name', '').split())[:30]
    password = request.form.get('password', '').strip()
    player_ip = get_device_id()

    if not name:
        return redirect(url_for('join_page', room_name=room_name, error='Please enter your name'))

    # Already a player somewhere? Resume that session instead of creating a duplicate.
    _, _, existing = _find_player_session()
    if existing:
        return redirect(url_for('play'), code=303)

    with lock:
        if room.get('player_password'):
            if not password or password != room.get('player_password'):
                return redirect(url_for('join_page', room_name=room_name, error='Incorrect room password'))

        existing_name_player = next((p for p in room['players'] if p['name'].lower() == name.lower()), None)
        if existing_name_player:
            return redirect(url_for('join_page', room_name=room_name, error=f'"{name}" is already taken in this room - try another name'))

        player = {'name': name, 'device_id': player_ip}
        _ensure_player_token(player)
        room['players'].append(player)
        _assign_chat_color_for_player(room, name)

    # Post/Redirect/Get: the player screen lives at a stable GET URL
    resp = make_response(redirect(url_for('play'), code=303))
    return set_player_cookies(resp, room_name, player)



@app.route('/api/rooms/<room_name>/set-player-password', methods=['POST'])
def api_set_player_password(room_name):
    # Only host may set player password
    room = get_room_or_404(room_name)
    if not room:
        return jsonify({'error': 'Room not found or expired'}), 404

    host_token = request.cookies.get('host_token')
    host_room = request.cookies.get('host_room')
    if not host_token or host_room != room_name or host_token != room.get('host_token'):
        return jsonify({'error': 'Unauthorized'}), 403

    password = request.form.get('password', '').strip()
    with lock:
        if password:
            room['player_password'] = password
        else:
            room['player_password'] = None

    return jsonify({'success': True, 'password_set': room['player_password'] is not None})

@app.route('/api/rooms/<room_name>/players', methods=['GET'])
def api_players(room_name):
    room = get_room_or_404(room_name)
    if not room:
        return jsonify({'error': 'Room not found or expired'}), 404

    with lock:
        # Basic room info
        data = {
            'players': [p['name'] for p in room['players']],
            'count': len(room['players']),
            'password_set': room.get('player_password') is not None,
            'game_started': room.get('game_started', False),
            'assignments': {},
            'eliminated_players': room.get('eliminated_players', []),
            'chat_colors': room.get('chat_colors', {}),
            'roles': room.get('roles', [])
        }
        # also include lightweight game-state pieces so player clients can render moderator dashboard
        data['phase'] = room.get('phase', 'lobby')
        data['night_step'] = room.get('night_step')
        data['last_night_events'] = room.get('last_night_events', {})
        data['last_night_killed'] = (room.get('last_night_events') or {}).get('killed', [])
        data['last_night_muted'] = (room.get('last_night_events') or {}).get('muted', None)
        # include a compact current_night_step description
        nstep = _current_night_step(room)
        if nstep and nstep.get('info'):
            data['current_night_step'] = {'index': nstep.get('index'), 'name': nstep.get('info').get('name'), 'actions': nstep.get('info').get('actions')}
        else:
            data['current_night_step'] = None
        # indicate whether the current night step already has an action recorded on the server
        try:
            if nstep and nstep.get('info'):
                step_actions = nstep.get('info', {}).get('actions', []) or []
                na = room.get('night_actions', {})
                data['current_night_step_completed'] = any(a in na for a in step_actions)
            else:
                data['current_night_step_completed'] = False
        except Exception:
            data['current_night_step_completed'] = False

        # indicate whether the current night step already has an action recorded on the server
        try:
            if nstep and nstep.get('info'):
                step_actions = nstep.get('info', {}).get('actions', []) or []
                na = room.get('night_actions', {})
                data['current_night_step_completed'] = any(a in na for a in step_actions)
            else:
                data['current_night_step_completed'] = False
        except Exception:
            data['current_night_step_completed'] = False

        # Determine the requesting player (prefer player_name cookie, fallback to device mapping)
        requester = request.cookies.get('player_name')
        if not requester:
            device_id = get_device_id()
            for p in room.get('players', []):
                if p.get('device_id') == device_id:
                    requester = p['name']
                    break

    # Provide visible roles tailored to the requesting player (e.g., mafia see other mafias and their roles)
        visible = []
        if data['game_started'] and requester and requester in room.get('assignments', {}):
            # ensure assignment_factions exists
            assignment_factions = room.get('assignment_factions', {})
            requester_faction = assignment_factions.get(requester) or get_faction_for_role(room['assignments'].get(requester))

            if requester_faction and requester_faction.lower() == 'mafia':
                # collect all players whose assigned faction is Mafia
                for player_name, assigned_role in room.get('assignments', {}).items():
                    pf = assignment_factions.get(player_name) or get_faction_for_role(assigned_role)
                    if pf and pf.lower() == 'mafia':
                        visible.append({
                            'name': player_name,
                            'role': assigned_role,
                            'faction': pf
                        })

        data['visible_roles'] = visible
        # Full role assignments only for the host and eliminated spectators; a player
        # only ever sees their own role (prevents peeking at roles via the API).
        if room.get('game_started'):
            if _is_host(room_name, room) or (requester and requester in room.get('eliminated_players', [])):
                data['assignments'] = dict(room.get('assignments', {}))
            elif requester and requester in room.get('assignments', {}):
                data['assignments'] = {requester: room['assignments'][requester]}
        # interactive_mode flag for clients (host may toggle)
        data['interactive_mode'] = bool(room.get('interactive_mode', True))
        # If this requesting player has a pending suicide prompt (host-initiated lynch of a suicide bomber),
        # surface it so the player's client can render a prompt before being moved to eliminated state.
        try:
            requester_name = requester
            pending = room.get('pending_suicide', {}) or {}
            if requester_name and requester_name in pending:
                # provide choices (alive players excluding self)
                choices = pending.get(requester_name, {}).get('choices', [])
                data['suicide_prompt'] = {'active': True, 'choices': choices}
            else:
                data['suicide_prompt'] = {'active': False}
        except Exception:
            data['suicide_prompt'] = {'active': False}

        # expose voting state for players so clients can show current voter and running log
        try:
            voting = room.get('voting') or {}
            if voting:
                data['voting'] = {
                    'active': bool(voting.get('active')),
                    'current_voter': voting.get('current_voter'),
                    'votes_log': list(voting.get('votes_log', [])),
                    'tally': dict(voting.get('tally', {})),
                    'reset': bool(voting.get('reset', False))
                }
            else:
                data['voting'] = {'active': False}
        except Exception:
            data['voting'] = {'active': False}

    return jsonify(data)


@app.route('/api/rooms/<room_name>/set-interactive', methods=['POST'])
def api_set_interactive(room_name):
    """Host-only: set interactive mode for the room. Expects form param 'interactive' as 'true'/'false'."""
    room = get_room_or_404(room_name)
    if not room:
        return jsonify({'error': 'Room not found or expired'}), 404

    host_token = request.cookies.get('host_token')
    host_room = request.cookies.get('host_room')
    if not host_token or host_room != room_name or host_token != room.get('host_token'):
        return jsonify({'error': 'Unauthorized'}), 403

    val = request.form.get('interactive')
    if val is None:
        return jsonify({'error': 'interactive parameter required'}), 400

    interactive = str(val).lower() in ['1', 'true', 'yes', 'on']
    with lock:
        room['interactive_mode'] = interactive

    return jsonify({'success': True, 'interactive_mode': room['interactive_mode']})

@app.route('/api/rooms/<room_name>/roles', methods=['POST'])
def api_add_role(room_name):
    room = get_room_or_404(room_name)
    if not room:
        return jsonify({'error': 'Room not found or expired'}), 404

    # only host may add roles
    host_token = request.cookies.get('host_token')
    host_room = request.cookies.get('host_room')
    if not host_token or host_room != room_name or host_token != room.get('host_token'):
        return jsonify({'error': 'Unauthorized'}), 403

    role_name = request.form.get('role_name', '').strip()
    role_count = request.form.get('role_count', '1')
    role_faction = request.form.get('role_faction', '').strip()

    if not role_name:
        return jsonify({'error': 'Role name is required'}), 400

    try:
        count = int(role_count)
        if count < 1:
            return jsonify({'error': 'Role count must be at least 1'}), 400
    except ValueError:
        return jsonify({'error': 'Invalid role count'}), 400

    with lock:
        room['roles'].append({'name': role_name, 'count': count, 'faction': role_faction})

    return jsonify({'success': True})


@app.route('/api/rooms/<room_name>/start-voting', methods=['POST'])
def api_start_voting(room_name):
    """Host starts a day voting sequence. Randomize prompt order and initialize voting state.
    Only host may start voting."""
    room = get_room_or_404(room_name)
    if not room:
        return jsonify({'error': 'Room not found or expired'}), 404

    host_token = request.cookies.get('host_token')
    host_room = request.cookies.get('host_room')
    if not host_token or host_room != room_name or host_token != room.get('host_token'):
        return jsonify({'error': 'Unauthorized'}), 403

    with lock:
        # only allow when in day phase
        if room.get('phase') != 'day':
            return jsonify({'error': 'Voting may only be started during day phase'}), 400

        alive = _alive_players(room)
        import random
        order = alive[:]
        random.shuffle(order)

        room['voting'] = {
            'active': True,
            'order': order,
            'current_index': 0,
            'current_voter': order[0] if order else None,
            'tally': {},
            'votes_log': []  # list of {voter, choice}
        }
        # bump voting version so SSE clients can detect an initial state change
        room['voting_version'] = room.get('voting_version', 0) + 1

    return jsonify({'success': True, 'order': order})


@app.route('/api/rooms/<room_name>/vote', methods=['POST'])
def api_submit_vote(room_name):
    """Endpoint for players to submit their vote during a running voting session.
    Expects form param 'choice'. The requesting player must be the current voter.
    """
    room = get_room_or_404(room_name)
    if not room:
        return jsonify({'error': 'Room not found or expired'}), 404

    requester = request.cookies.get('player_name')
    if not requester:
        return jsonify({'error': 'Unauthorized - must be a player in room'}), 403

    choice = request.form.get('choice', '').strip()
    if not choice:
        return jsonify({'error': 'choice is required'}), 400

    with lock:
        voting = room.get('voting')
        if not voting or not voting.get('active'):
            return jsonify({'error': 'No active voting session'}), 400

        current = voting.get('current_voter')
        if requester != current:
            return jsonify({'error': 'Not your turn to vote', 'current_voter': current}), 403

        # only allow voting for alive players
        if choice not in _alive_players(room):
            return jsonify({'error': 'Invalid vote target'}), 400

        # record vote
        voting.setdefault('votes_log', []).append({'voter': requester, 'choice': choice})
        voting.setdefault('tally', {})[choice] = voting.setdefault('tally', {}).get(choice, 0) + 1

        # bump voting version so SSE clients know voting state changed
        room['voting_version'] = room.get('voting_version', 0) + 1

        # advance to next voter
        idx = voting.get('current_index', 0) + 1
        if idx >= len(voting.get('order', []) if voting.get('order') else []):
            # voting complete
            voting['active'] = False
            voting['current_index'] = None
            voting['current_voter'] = None
            # attach last_day_events.votes maybe for host summary
            room['last_day_events'] = room.get('last_day_events', {})
            room['last_day_events']['votes_log'] = list(voting.get('votes_log', []))
        else:
            voting['current_index'] = idx
            voting['current_voter'] = voting.get('order', [])[idx]

    return jsonify({'success': True, 'next_voter': room.get('voting', {}).get('current_voter'), 'tally': room.get('voting', {}).get('tally', {})})


@app.route('/api/rooms/<room_name>/reset-voting', methods=['POST'])
def api_reset_voting(room_name):
    """Host-only: clear current voting state for the room and notify clients.
    This allows the host to reset the voting dashboard for everyone so they can start a new voting round.
    """
    room = get_room_or_404(room_name)
    if not room:
        return jsonify({'error': 'Room not found or expired'}), 404

    host_token = request.cookies.get('host_token')
    host_room = request.cookies.get('host_room')
    if not host_token or host_room != room_name or host_token != room.get('host_token'):
        return jsonify({'error': 'Unauthorized'}), 403

    with lock:
        # clear voting state but include an explicit reset flag so clients can react immediately
        room['voting'] = {
            'active': False,
            'current_voter': None,
            'votes_log': [],
            'tally': {},
            'reset': True
        }
        room['voting_version'] = room.get('voting_version', 0) + 1

    return jsonify({'success': True})


## ----------------- Interactive game flow (night/day) -----------------

def _init_night_state(room):
    """Initialize per-night action containers."""
    room['phase'] = 'night'
    room['night_no'] = room.get('night_no', 0) + 1
    # yesterday's vote is over; clear it so a fresh day starts clean
    room['voting'] = {}
    room['voting_version'] = room.get('voting_version', 0) + 1
    room['pending_suicide'] = {}
    # night_step is an index into NIGHT_SEQUENCE (0-based)
    room['night_step'] = 0
    # night_actions will only include keys for actions that have been performed
    # (presence of a key indicates the corresponding role has acted this night).
    room['night_actions'] = {
        'mafia_final_chooser': None
    }
    # per-player private night reports (e.g., cop result)
    room['night_reports'] = {}
    # last night events to be revealed during day (killed list and muted)
    room['last_night_events'] = {'killed': [], 'muted': None}

    # Decide who may finalize the mafia kill this night (priority: godfather, then framer, else one random mafia)
    try:
        # find godfather alive
        godf = next((p for p, r in room.get('assignments', {}).items() if (r or '').lower().find('godfather') != -1 and p not in room.get('eliminated_players', [])), None)
        if godf:
            room['night_actions']['mafia_final_chooser'] = godf
        else:
            # framer if present will pick in its phase; but if no godfather, framer may be allowed to be finalizer — pick framer if alive
            framer = next((p for p, r in room.get('assignments', {}).items() if (r or '').lower().find('framer') != -1 and p not in room.get('eliminated_players', [])), None)
            if framer:
                room['night_actions']['mafia_final_chooser'] = framer
            else:
                # pick one alive mafia at random deterministically using player list order
                mafs = _alive_of_faction(room, 'mafia')
                if mafs:
                    # If there's exactly one alive mafia and their role is a suicide bomber,
                    # promote them to the mafia_final_chooser so they can perform mafia_final
                    # (this allows lone suicide bomber to act as mafia chooser at night).
                    if len(mafs) == 1:
                        lone = mafs[0]
                        lone_role = room.get('assignments', {}).get(lone, '') or ''
                        if (lone_role.lower().find('suicide') != -1 or lone_role.lower().find('bomber') != -1):
                            room['night_actions']['mafia_final_chooser'] = lone
                        else:
                            room['night_actions']['mafia_final_chooser'] = sorted(mafs)[0]
                    else:
                        # choose first alive mafia deterministically
                        room['night_actions']['mafia_final_chooser'] = sorted(mafs)[0]
                else:
                    room['night_actions']['mafia_final_chooser'] = None
    except Exception:
        room['night_actions']['mafia_final_chooser'] = None

    # After initializing, auto-advance through any steps that should be skipped
    # Cap iterations to avoid infinite loops in case of logic problems
    try:
        max_iters = len(NIGHT_SEQUENCE) + 2
        iters = 0
        while _should_auto_advance(room) and iters < max_iters:
            _advance_night_step(room)
            iters += 1
    except Exception:
        # On any unexpected error, leave the night_step as initialized (safe fallback)
        pass


# Define the sequential steps for the night. Each step lists allowed action types.
NIGHT_SEQUENCE = [
    {'name': 'mafia', 'actions': ['mafia_final']},
    {'name': 'framer', 'actions': ['framer_pick']},
    {'name': 'cop', 'actions': ['cop_check']},
    {'name': 'doctor', 'actions': ['doctor_save']},
    {'name': 'bodyguard', 'actions': ['bodyguard_save']},
    {'name': 'vigilante', 'actions': ['vigilante_kill']},
    {'name': 'sheriff', 'actions': ['sheriff_mute']},
]


def _current_night_step(room):
    idx = room.get('night_step', 0) or 0
    if idx < 0:
        idx = 0
    if idx >= len(NIGHT_SEQUENCE):
        return {'index': idx, 'info': None}
    return {'index': idx, 'info': NIGHT_SEQUENCE[idx]}


def _advance_night_step(room):
    # Move to next defined night step; if past last step, remain at last (host may call start-day)
    idx = room.get('night_step', 0) or 0
    if idx < len(NIGHT_SEQUENCE) - 1:
        room['night_step'] = idx + 1
        return True
    return False


def _alive_of_faction(room, faction_name):
    return [p for p in _alive_players(room) if (room.get('assignment_factions', {}).get(p) or get_faction_for_role(room.get('assignments', {}).get(p, '')) or '').lower() == faction_name.lower()]


def _any_alive_with_role_keyword(room, keyword):
    key = keyword.lower()
    for p, r in room.get('assignments', {}).items():
        if p in room.get('eliminated_players', []):
            continue
        if (r or '').lower().find(key) != -1:
            return True
    return False


def _should_auto_advance(room):
    """Decide whether to auto-advance to the next night step based on submitted actions and alive roles."""
    step = _current_night_step(room)
    info = step.get('info')
    if not info:
        return False
    name = info.get('name')
    actions = room.get('night_actions', {})

    # mafia step: advance if no mafia exist, mafia_final exists OR (no godfather alive and framer set)
    if name == 'mafia':
        # if there are no mafias alive, skip mafia step
        maf_alive = _alive_of_faction(room, 'mafia')
        if not maf_alive:
            return True
        # if mafia_final key present -> done (treat explicit "no kill" as an act)
        if 'mafia_final' in actions:
            return True
        # if godfather alive, wait for mafia_final
        godf = next((p for p, r in room.get('assignments', {}).items() if (r or '').lower().find('godfather') != -1 and p not in room.get('eliminated_players', [])), None)
        if godf:
            return False
        # no godfather alive: framer may choose or use suggestions
        if 'framer_pick' in actions:
            return True
        return False
        return False

    # framer step: advance when framer_pick present or no framer alive
    if name == 'framer':
        if 'framer_pick' in actions:
            return True
        if not _any_alive_with_role_keyword(room, 'framer'):
            return True
        return False

    # cop step
    if name == 'cop':
        if 'cop_check' in actions:
            return True
        # Sheriff is a separate role that mutes (does not perform cop checks). Only cop/detective roles count here.
        if not _any_alive_with_role_keyword(room, 'cop') and not _any_alive_with_role_keyword(room, 'detective'):
            return True
        return False

    # doctor step
    if name == 'doctor':
        # consider explicit doctor_save presence (including None) as acted so doctor isn't re-prompted when they choose "no save"
        if 'doctor_save' in actions:
            return True
        if not _any_alive_with_role_keyword(room, 'doctor') and not _any_alive_with_role_keyword(room, 'medic'):
            return True
        return False

    # bodyguard
    if name == 'bodyguard':
        # treat explicit choice (including None meaning "no protect") as acted
        if 'bodyguard_save' in actions:
            return True
        if not _any_alive_with_role_keyword(room, 'bodyguard') and not _any_alive_with_role_keyword(room, 'guard'):
            return True
        return False

    # vigilante
    if name == 'vigilante':
        if 'vigilante_kill' in actions:
            return True
        if not _any_alive_with_role_keyword(room, 'vigilante'):
            return True
        return False

    # sheriff
    if name == 'sheriff':
        if 'sheriff_mute' in actions:
            return True
        if not _any_alive_with_role_keyword(room, 'sheriff'):
            return True
        return False

    return False


def _auto_advance_until_valid(room):
    """Advance night_step while the current step should be auto-skipped.
    Bounded loop to avoid infinite advancement in case of logic errors.
    """
    try:
        max_iters = len(NIGHT_SEQUENCE) + 3
        iters = 0
        # keep advancing while current step indicates it should auto-advance
        while _should_auto_advance(room) and iters < max_iters:
            _advance_night_step(room)
            iters += 1
    except Exception:
        # silently ignore errors and leave room state as-is
        pass


def _resolve_night_actions(room):
    """Resolve night actions deterministically and update room state.
    Returns a dict with keys: 'killed' (list), 'muted' (player or None).
    Rules:
    - Only consider actions whose keys are present in room['night_actions'].
    - If an action key exists with value None, that means the role explicitly chose to do nothing.
    - Doctor save prevents death of the saved target.
    - Bodyguard protecting a target causes the bodyguard to die instead of the target (if bodyguard exists and alive).
    - Multiple kill attempts can target the same player; doctor can save to prevent death.
    - Only alive players may be targeted; invalid targets are ignored.
    """
    actions = room.get('night_actions', {}) or {}
    alive = set(_alive_players(room))

    # helper to normalize target presence and validity
    def valid_target(key):
        if key not in actions:
            return None
        t = actions.get(key)
        if not t:
            return None
        # only accept if currently alive
        return t if t in alive else None

    # Determine attempted kills
    attempts = []  # list of (source, target)
    # mafia kill: only if key present and target valid
    mafia_target = valid_target('mafia_final')
    if mafia_target:
        attempts.append(('mafia', mafia_target))

    vigilante_target = valid_target('vigilante_kill')
    if vigilante_target:
        attempts.append(('vigilante', vigilante_target))

    # Doctor save: may be present with None (explicit no-save) or a valid target
    doctor_save = None
    if 'doctor_save' in actions:
        ds = actions.get('doctor_save')
        if ds and ds in alive:
            doctor_save = ds
        else:
            doctor_save = None

    # Bodyguard protection (may be explicit None)
    bodyguard_save = None
    if 'bodyguard_save' in actions:
        bg = actions.get('bodyguard_save')
        if bg and bg in alive:
            bodyguard_save = bg
        else:
            bodyguard_save = None

    # find the bodyguard player's name (first alive with role name containing 'bodyguard' or 'guard')
    bodyguard_name = None
    for p, r in room.get('assignments', {}).items():
        if p in room.get('eliminated_players', []):
            continue
        if (r or '').lower().find('bodyguard') != -1 or (r or '').lower().find('guard') != -1:
            bodyguard_name = p
            break

    deaths = []
    for source, target in attempts:
        if not target:
            continue
        # doctor saves
        if doctor_save and target == doctor_save:
            continue
        # bodyguard protection
        if bodyguard_save and target == bodyguard_save and bodyguard_name and bodyguard_name not in room.get('eliminated_players', []):
            # bodyguard dies instead of target
            if bodyguard_name not in deaths:
                deaths.append(bodyguard_name)
            continue
        # otherwise target dies
        if target not in deaths:
            deaths.append(target)

    # Filter out already eliminated (safety)
    deaths = [d for d in deaths if d and d not in room.get('eliminated_players', [])]

    # Apply eliminations
    for d in deaths:
        room.setdefault('eliminated_players', []).append(d)

    # muted target if present
    muted = actions.get('sheriff_mute') if 'sheriff_mute' in actions else None

    # Persist night_reports were already handled by cop action; leave as-is
    room['last_night_events'] = {'killed': deaths, 'muted': muted}

    # check win condition and set phase accordingly will be done by caller
    return {'killed': deaths, 'muted': muted}


def _start_game(room):
    room['game_started'] = True
    room['night_no'] = 0
    room['eliminated_players'] = []
    room['phase'] = 'lobby'
    room['game_over'] = False
    room['winner'] = None


def _get_requesting_player(room):
    """Identify the requesting player in `room`: session token first, then device id,
    then the legacy player_name cookie. Caller may hold lock."""
    token = request.cookies.get('player_token')
    if token:
        for p in room.get('players', []):
            if p.get('token') == token:
                return p['name']
    device_id = request.cookies.get('device_id')
    if device_id:
        for p in room.get('players', []):
            if p.get('device_id') == device_id:
                return p['name']
    return request.cookies.get('player_name')


def _role_of(room, player_name):
    return room.get('assignments', {}).get(player_name)


def _faction_of_role(room, role_name):
    # prefer assignment_factions if present
    if 'assignment_factions' in room:
        for p, r in room.get('assignments', {}).items():
            pass
    return get_faction_for_role(role_name)


def _alive_players(room):
    return [p['name'] for p in room.get('players', []) if p['name'] not in room.get('eliminated_players', [])]


def _count_alive_by_faction(room, faction_name):
    alive = _alive_players(room)
    c = 0
    for a in alive:
        f = room.get('assignment_factions', {}).get(a) or get_faction_for_role(room.get('assignments', {}).get(a))
        if f and f.lower() == faction_name.lower():
            c += 1
    return c


def _check_win_condition(room):
    # villagers win if no mafias left
    mafias = _count_alive_by_faction(room, 'mafia')
    villagers = len(_alive_players(room)) - mafias
    if mafias == 0:
        return 'villagers'
    # mafias win if mafias >= villagers
    if mafias >= max(1, villagers):
        return 'mafia'
    return None



@app.route('/api/rooms/<room_name>/lynch', methods=['POST'])
def api_lynch(room_name):
    """Host/moderator submits the lynch result at end of day. Accepts 'player_name' to kill and optional 'suicide_target'
    if the lynched player is a suicide bomber, the suicide_target (if provided) will also die.
    """
    room = get_room_or_404(room_name)
    if not room:
        return jsonify({'error': 'Room not found or expired'}), 404

    host_token = request.cookies.get('host_token')
    host_room = request.cookies.get('host_room')
    if not host_token or host_room != room_name or host_token != room.get('host_token'):
        return jsonify({'error': 'Unauthorized'}), 403

    player_name = request.form.get('player_name', '').strip()
    suicide_target = request.form.get('suicide_target', '').strip() or None

    if not player_name:
        return jsonify({'error': 'player_name is required'}), 400

    with lock:
        if player_name in room.get('eliminated_players', []):
            return jsonify({'error': 'Player already eliminated'}), 400

        # ensure player exists
        if not any(p['name'] == player_name for p in room.get('players', [])):
            return jsonify({'error': 'Player not found in room'}), 404

        # handle suicide bomber specially: if the lynched player's role indicates suicide bomber and
        # no suicide_target provided, create a pending prompt for that player to choose a victim.
        role = room.get('assignments', {}).get(player_name, '') or ''
        is_suicide = (role.lower().find('suicide') != -1 or role.lower().find('bomber') != -1)

        if is_suicide and not suicide_target:
            # Build list of alive choices excluding the bomber themself
            alive = [p['name'] for p in room.get('players', []) if p['name'] not in room.get('eliminated_players', []) and p['name'] != player_name]
            # Initialize pending_suicide mapping if not present
            room.setdefault('pending_suicide', {})
            room['pending_suicide'][player_name] = {'choices': alive, 'created_at': time.time()}

            # do NOT yet add the bomber to eliminated_players; wait for their selection endpoint
            room['last_day_events'] = {'lynched': player_name, 'suicide_killed': None}

            # return a special response indicating the bomber was prompted
            return jsonify({'success': True, 'lynched': player_name, 'suicide_prompted': True, 'choices': alive, 'winner': room.get('winner')})

        # eliminate the lynched player immediately (non-suicide or suicide with provided target)
        room.setdefault('eliminated_players', []).append(player_name)

        # if suicide_target provided, handle it
        if is_suicide and suicide_target and suicide_target not in room.get('eliminated_players', []):
            # ensure target exists and is alive
            if any(p['name'] == suicide_target for p in room.get('players', [])):
                room.setdefault('eliminated_players', []).append(suicide_target)

        # record daytime event
        room['last_day_events'] = {'lynched': player_name, 'suicide_killed': suicide_target}

        # check win condition
        winner = _check_win_condition(room)
        if winner:
            room['game_over'] = True
            room['winner'] = winner
            room['phase'] = 'finished'

    return jsonify({'success': True, 'lynched': player_name, 'suicide_killed': suicide_target, 'winner': room.get('winner')})


@app.route('/api/rooms/<room_name>/start-game', methods=['POST'])
def api_start_game(room_name):
    """Host starts the game: mark game started and move to first night."""
    room = get_room_or_404(room_name)
    if not room:
        return jsonify({'error': 'Room not found or expired'}), 404

    host_token = request.cookies.get('host_token')
    host_room = request.cookies.get('host_room')
    if not host_token or host_room != room_name or host_token != room.get('host_token'):
        return jsonify({'error': 'Unauthorized'}), 403

    with lock:
        # require assignments to exist
        if not room.get('assignments'):
            return jsonify({'error': 'Roles not assigned'}), 400
        # Mark game as started
        _start_game(room)
        # If interactive mode is enabled for this room, initialize night state and enter night phase
        # Otherwise (non-interactive mode), avoid any night/day phase logic and keep the game in a non-interactive day state
        if room.get('interactive_mode', True):
            # Initialize night state so Start Game behaves as before and enters night phase
            _init_night_state(room)
        else:
            # Non-interactive mode: set phase to 'day' and ensure no night state is initialized
            room['phase'] = 'day'
            room.pop('current_night_step', None)
            room.pop('night_state', None)

    return jsonify({'success': True, 'phase': room.get('phase')})


@app.route('/api/rooms/<room_name>/start-night', methods=['POST'])
def api_start_night(room_name):
    """Host triggers transition to night: clear previous night state and start new night."""
    room = get_room_or_404(room_name)
    if not room:
        return jsonify({'error': 'Room not found or expired'}), 404

    host_token = request.cookies.get('host_token')
    host_room = request.cookies.get('host_room')
    if not host_token or host_room != room_name or host_token != room.get('host_token'):
        return jsonify({'error': 'Unauthorized'}), 403

    with lock:
        if room.get('game_over'):
            return jsonify({'error': 'Game already over'}), 400
        _init_night_state(room)

    return jsonify({'success': True, 'phase': 'night'})


@app.route('/api/rooms/<room_name>/advance-night-step', methods=['POST'])
def api_advance_night_step(room_name):
    room = get_room_or_404(room_name)
    if not room:
        return jsonify({'error': 'Room not found or expired'}), 404

    host_token = request.cookies.get('host_token')
    host_room = request.cookies.get('host_room')
    if not host_token or host_room != room_name or host_token != room.get('host_token'):
        return jsonify({'error': 'Unauthorized'}), 403

    with lock:
        if room.get('phase') != 'night':
            return jsonify({'error': 'Not in night phase'}), 400

        # ensure night_step is set to a valid step (skip steps for roles that don't exist)
        _auto_advance_until_valid(room)
        advanced = _advance_night_step(room)
        return jsonify({'success': True, 'advanced': advanced, 'night_step': room.get('night_step')})


def _start_day(room):
    """Resolve the night and move the room to day (or finished). Caller holds `lock` and has
    checked the room is in the night phase. Used by the host's start-day button and when the
    last valid night action is completed."""
    # Resolve night actions via helper
    actions = room.get('night_actions', {})
    framer_pick = actions.get('framer_pick')

    resolved = _resolve_night_actions(room)
    deaths = resolved.get('killed', [])
    muted = resolved.get('muted')

    # generate private reports (cop) — if cop action was taken it should already have been persisted in api_night_action,
    # but ensure cop result exists if cop_check key present
    room['night_reports'] = room.get('night_reports', {})
    cop_target = actions.get('cop_check') if 'cop_check' in actions else None
    if cop_target:
        role = room.get('assignments', {}).get(cop_target)
        revealed = ''
        if role and role.lower().find('godfather') != -1:
            revealed = 'Villager'
        elif framer_pick and cop_target == framer_pick:
            revealed = 'Mafia'
        else:
            revealed = room.get('assignment_factions', {}).get(cop_target) or get_faction_for_role(role) or 'Unknown'

        cop_players = [p for p, r in room.get('assignments', {}).items() if (r or '').lower().find('cop') != -1 or (r or '').lower().find('sheriff') != -1]
        for cp in cop_players:
            room.setdefault('night_reports', {})[cp] = {'checked': cop_target, 'result': revealed}

    # check for win condition
    winner = _check_win_condition(room)
    if winner:
        room['game_over'] = True
        room['winner'] = winner
        room['phase'] = 'finished'
    else:
        room['phase'] = 'day'

    return {'killed': deaths, 'muted': actions.get('sheriff_mute'), 'phase': room.get('phase'), 'winner': room.get('winner')}


def _night_complete(room):
    """True when every night role that is present has acted (same rule the host screen uses)."""
    return room.get('phase') == 'night' and all((s['done'] or not s['present']) for s in _night_steps_overview(room))


@app.route('/api/rooms/<room_name>/start-day', methods=['POST'])
def api_start_day(room_name):
    """Host resolves night actions and moves to day; reveals killed players and muted player."""
    room = get_room_or_404(room_name)
    if not room:
        return jsonify({'error': 'Room not found or expired'}), 404

    host_token = request.cookies.get('host_token')
    host_room = request.cookies.get('host_room')
    if not host_token or host_room != room_name or host_token != room.get('host_token'):
        return jsonify({'error': 'Unauthorized'}), 403

    with lock:
        if room.get('phase') != 'night':
            return jsonify({'error': 'Not in night phase'}), 400
        result = _start_day(room)

    return jsonify({'success': True, **result})


@app.route('/api/rooms/<room_name>/action', methods=['POST'])
def api_night_action(room_name):
    """Submit a night action for the requesting player. Actions vary by role:
    action_type: mafia_final|framer_pick|doctor_save|cop_check|vigilante_kill|bodyguard_save|sheriff_mute
    target: player name or empty for none
    """
    room = get_room_or_404(room_name)
    if not room:
        return jsonify({'error': 'Room not found or expired'}), 404

    with lock:
        if room.get('phase') != 'night':
            return jsonify({'error': 'Not in night phase'}), 400
        # skip steps whose role is absent/dead before validating the action's turn
        _auto_advance_until_valid(room)

        requester = _get_requesting_player(room)
        if not requester:
            return jsonify({'error': 'Unauthorized - must be a player in the room'}), 403
        if requester in room.get('eliminated_players', []):
            return jsonify({'error': 'Eliminated players cannot act'}), 400

        role = room.get('assignments', {}).get(requester, '')
        action_type = request.form.get('action_type', '').strip()
        target = request.form.get('target', '').strip() or None

        actions = room.setdefault('night_actions', {})

        # Enforce sequential night step: only allow actions that belong to the current night step
        step = _current_night_step(room)
        info = step.get('info')
        if info:
            allowed = info.get('actions', [])
            # allow the designated mafia_final_chooser to submit mafia_final even if the current
            # step isn't the mafia step (e.g., chooser is a Framer who acts in the framer step)
            chooser = room.get('night_actions', {}).get('mafia_final_chooser')
            if action_type not in allowed:
                if not (action_type == 'mafia_final' and chooser and requester == chooser):
                    return jsonify({'error': f'Action not allowed at this night step ({info.get("name")})'}), 400

        # Validate target must be alive unless action allows otherwise
        if target and target not in _alive_players(room):
            return jsonify({'error': 'Target not found or not alive'}), 400

        # Role-based permission checks
        lowrole = (role or '').lower()
        if action_type == 'mafia_final':
            # only the designated mafia_final_chooser may finalize
            chooser = room.get('night_actions', {}).get('mafia_final_chooser')
            if chooser and requester != chooser:
                return jsonify({'error': 'Only the designated mafia chooser may make the final mafia kill choice'}), 403
            # If no chooser set, only allow if requester is mafia
            if not chooser:
                if (room.get('assignment_factions', {}).get(requester) or get_faction_for_role(role) or '').lower() != 'mafia':
                    return jsonify({'error': 'Only mafias may select the final kill'}), 403
            # record the choice explicitly (key presence means acted; value may be None for no kill)
            actions['mafia_final'] = target
            _auto_advance_until_valid(room)
            return jsonify({'success': True})

        if action_type == 'framer_pick':
            if lowrole.find('framer') == -1:
                return jsonify({'error': 'Only Framer may perform this action'}), 403
            actions['framer_pick'] = target
            # If no godfather, framer becomes mafia_final chooser
            godf = next((p for p, r in room.get('assignments', {}).items() if (r or '').lower().find('godfather') != -1 and p not in room.get('eliminated_players', [])), None)
            if not godf:
                # If there is no godfather alive, the framer may act as the mafia final chooser.
                # Do NOT record the mafia_final kill here (framer's chosen target is only for framing).
                # Instead, mark the framer as the mafia_final_chooser so they (the framer) may submit
                # the actual mafia_final action during their step (or immediately if client allows).
                room.setdefault('night_actions', {})['mafia_final_chooser'] = requester
            _auto_advance_until_valid(room)
            return jsonify({'success': True})

        if action_type == 'doctor_save':
            if lowrole.find('doctor') == -1 and lowrole.find('medic') == -1:
                return jsonify({'error': 'Only Doctor/Medic may perform this action'}), 403
            # allow explicit None to represent choosing not to save anyone
            actions['doctor_save'] = target
            _auto_advance_until_valid(room)
            return jsonify({'success': True})

        if action_type == 'cop_check':
            # Only Cop or Detective may perform investigative checks; Sheriff does NOT reveal roles (it mutes instead).
            if lowrole.find('cop') == -1 and lowrole.find('detective') == -1:
                return jsonify({'error': 'Only Cop/Sheriff/Detective may perform this action'}), 403
            actions['cop_check'] = target
            _auto_advance_until_valid(room)
            if not target:
                return jsonify({'success': True})

            # Build immediate cop result according to same rules used on start-day
            role = room.get('assignments', {}).get(target)
            framer_pick = room.get('night_actions', {}).get('framer_pick')
            revealed = ''
            if role and role.lower().find('godfather') != -1:
                revealed = 'Villager'
            elif framer_pick and target == framer_pick:
                revealed = 'Mafia'
            else:
                revealed = room.get('assignment_factions', {}).get(target) or get_faction_for_role(role) or 'Unknown'

            # attach to night_reports for persistence
            cop_players = [p for p, r in room.get('assignments', {}).items() if (r or '').lower().find('cop') != -1 or (r or '').lower().find('sheriff') != -1]
            for cp in cop_players:
                room.setdefault('night_reports', {})[cp] = {'checked': target, 'result': revealed}

            return jsonify({'success': True, 'cop_result': {'checked': target, 'result': revealed}})

        if action_type == 'vigilante_kill':
            if lowrole.find('vigilante') == -1:
                return jsonify({'error': 'Only Vigilante may perform this action'}), 403
            actions['vigilante_kill'] = target
            _auto_advance_until_valid(room)
            return jsonify({'success': True})

        if action_type == 'bodyguard_save':
            if lowrole.find('bodyguard') == -1 and lowrole.find('guard') == -1:
                return jsonify({'error': 'Only Bodyguard may perform this action'}), 403
            # allow empty target meaning choose not to protect
            actions['bodyguard_save'] = target
            _auto_advance_until_valid(room)
            return jsonify({'success': True})

        if action_type == 'sheriff_mute':
            # Only Sheriff may perform mute actions at this step
            if lowrole.find('sheriff') == -1:
                return jsonify({'error': 'Only Sheriff may perform this action'}), 403
            # presence of key indicates action taken; value may be None for explicit no-mute
            actions['sheriff_mute'] = target
            _auto_advance_until_valid(room)
            return jsonify({'success': True})

        return jsonify({'error': 'Unknown action or not permitted for your role'}), 400

        # unreachable


@app.route('/api/rooms/<room_name>/suicide', methods=['POST'])
def api_suicide_choice(room_name):
    """Endpoint called by a player who was lynched and is a suicide bomber.
    Expects form param 'target' with the chosen victim's player name. The requesting player
    must match a pending_suicide entry. Both the bomber and chosen target are then eliminated.
    """
    room = get_room_or_404(room_name)
    if not room:
        return jsonify({'error': 'Room not found or expired'}), 404

    requester = request.cookies.get('player_name')
    if not requester:
        return jsonify({'error': 'Unauthorized - must be a player in room'}), 403

    target = request.form.get('target', '').strip()
    if not target:
        return jsonify({'error': 'target is required'}), 400

    with lock:
        pending = room.get('pending_suicide', {}) or {}
        if requester not in pending:
            return jsonify({'error': 'No pending suicide prompt for this player'}), 400

        choices = pending.get(requester, {}).get('choices', [])
        if target not in choices:
            return jsonify({'error': 'Invalid target choice'}), 400

        # perform eliminations: bomber (requester) and selected target (if still alive)
        room.setdefault('eliminated_players', [])
        if requester not in room['eliminated_players']:
            room['eliminated_players'].append(requester)
        if target not in room['eliminated_players']:
            room['eliminated_players'].append(target)

        # record daytime event
        room['last_day_events'] = {'lynched': requester, 'suicide_killed': target}

        # clear pending prompt for requester
        try:
            room.get('pending_suicide', {}).pop(requester, None)
        except Exception:
            pass

        # check win condition
        winner = _check_win_condition(room)
        if winner:
            room['game_over'] = True
            room['winner'] = winner
            room['phase'] = 'finished'

    return jsonify({'success': True, 'lynched': requester, 'suicide_killed': target, 'winner': room.get('winner')})



@app.route('/api/rooms/<room_name>/game-state', methods=['GET'])
def api_game_state(room_name):
    """Return a tailored view of the current game state for clients.
    Includes phase, last night events (for day), visible roles, night reports for the requester, alive players, and assignments only when appropriate.
    """
    room = get_room_or_404(room_name)
    if not room:
        return jsonify({'error': 'Room not found or expired'}), 404

    with lock:
        # ensure clients see a valid night step by auto-advancing past absent-role steps
        if room.get('phase') == 'night':
            _auto_advance_until_valid(room)
        data = {
            'phase': room.get('phase', 'lobby'),
            'night_step': room.get('night_step'),
            'last_night_events': room.get('last_night_events', {}),
            # convenience top-level fields for clients that want flat access
            'last_night_killed': (room.get('last_night_events') or {}).get('killed', []),
            'last_night_muted': (room.get('last_night_events') or {}).get('muted', None),
            'alive_players': _alive_players(room),
            'game_started': room.get('game_started', False),
            'game_over': room.get('game_over', False),
            'winner': room.get('winner')
        }

        # include human-friendly current night step info
        nstep = _current_night_step(room)
        if nstep and nstep.get('info'):
            data['current_night_step'] = {'index': nstep.get('index'), 'name': nstep.get('info').get('name'), 'actions': nstep.get('info').get('actions')}
        else:
            data['current_night_step'] = None

        requester = _get_requesting_player(room)
        # include visible role info same as api_players
        visible = []
        if room.get('game_started') and requester and requester in room.get('assignments', {}):
            assignment_factions = room.get('assignment_factions', {})
            requester_faction = assignment_factions.get(requester) or get_faction_for_role(room['assignments'].get(requester))
            if requester_faction and requester_faction.lower() == 'mafia':
                for player_name, assigned_role in room.get('assignments', {}).items():
                    pf = room.get('assignment_factions', {}).get(player_name) or get_faction_for_role(assigned_role)
                    if pf and pf.lower() == 'mafia':
                        visible.append({'name': player_name, 'role': assigned_role, 'faction': pf})
        data['visible_roles'] = visible

        # include night_reports for the requester if present
        if requester and room.get('night_reports') and requester in room.get('night_reports'):
            data['night_report'] = room['night_reports'][requester]

        # If requester is mafia, include mafia_final and who may finalize (private to mafias)
        try:
            requester_faction = room.get('assignment_factions', {}).get(requester) or get_faction_for_role(room.get('assignments', {}).get(requester, ''))
            if requester and requester_faction and requester_faction.lower() == 'mafia':
                na = room.get('night_actions', {})
                data['mafia_final'] = na.get('mafia_final')
                data['mafia_final_chooser'] = na.get('mafia_final_chooser')
            else:
                data['mafia_final'] = None
                data['mafia_final_chooser'] = None
        except Exception:
            data['mafia_final'] = None
            data['mafia_final_chooser'] = None

        # expose voting state for host/players via game-state too
        try:
            voting = room.get('voting') or {}
            if voting:
                data['voting'] = {
                    'active': bool(voting.get('active')),
                    'current_voter': voting.get('current_voter'),
                    'votes_log': list(voting.get('votes_log', [])),
                    'tally': dict(voting.get('tally', {})),
                    'reset': bool(voting.get('reset', False))
                }
            else:
                data['voting'] = {'active': False}
        except Exception:
            data['voting'] = {'active': False}

    return jsonify(data)



# ----------------- Unified client state + live events -----------------

STEP_LABELS = {
    'mafia': 'Mafia', 'framer': 'Framer', 'cop': 'Cop', 'doctor': 'Doctor',
    'bodyguard': 'Bodyguard', 'vigilante': 'Vigilante', 'sheriff': 'Sheriff',
}
# night step -> (action key, role keywords that may perform it). Mirrors api_night_action.
STEP_ROLE_KEYWORDS = {
    'framer': ('framer_pick', ['framer']),
    'cop': ('cop_check', ['cop', 'detective']),
    'doctor': ('doctor_save', ['doctor', 'medic']),
    'bodyguard': ('bodyguard_save', ['bodyguard', 'guard']),
    'vigilante': ('vigilante_kill', ['vigilante']),
    'sheriff': ('sheriff_mute', ['sheriff']),
}


def _faction_of_player(room, name):
    return room.get('assignment_factions', {}).get(name) or get_faction_for_role(room.get('assignments', {}).get(name, '')) or ''


def _pending_action_for(room, name):
    """The night action `name` must take right now, or None. Caller holds lock."""
    if room.get('phase') != 'night' or not room.get('interactive_mode', True):
        return None
    if not name or name in room.get('eliminated_players', []) or name not in room.get('assignments', {}):
        return None
    info = _current_night_step(room).get('info')
    if not info:
        return None
    na = room.get('night_actions', {}) or {}
    step = info.get('name')
    role = (room.get('assignments', {}).get(name) or '').lower()
    if step == 'mafia':
        if 'mafia_final' in na:
            return None
        chooser = na.get('mafia_final_chooser')
        if chooser:
            return 'mafia_final' if chooser == name else None
        return 'mafia_final' if _faction_of_player(room, name).lower() == 'mafia' else None
    if step in STEP_ROLE_KEYWORDS:
        action, kws = STEP_ROLE_KEYWORDS[step]
        if action not in na and any(k in role for k in kws):
            return action
    return None


def _night_steps_overview(room):
    """Per-step progress for the host: does the role exist, is it done, what was chosen."""
    na = room.get('night_actions', {}) or {}
    cur = _current_night_step(room).get('index')
    steps = []
    for i, s in enumerate(NIGHT_SEQUENCE):
        action = s['actions'][0]
        if s['name'] == 'mafia':
            present = bool(_alive_of_faction(room, 'mafia'))
            actor = na.get('mafia_final_chooser')
        else:
            _, kws = STEP_ROLE_KEYWORDS[s['name']]
            present = any(_any_alive_with_role_keyword(room, k) for k in kws)
            actor = next((p for p, r in room.get('assignments', {}).items()
                          if p not in room.get('eliminated_players', []) and any(k in (r or '').lower() for k in kws)), None)
        steps.append({
            'name': s['name'], 'label': STEP_LABELS.get(s['name'], s['name'].title()),
            'action': action, 'present': present, 'done': action in na,
            'choice': na.get(action) if action in na else None,
            'actor': actor, 'current': i == cur,
        })
    return steps


@app.route('/api/rooms/<room_name>/state', methods=['GET'])
def api_room_state(room_name):
    """Everything one client needs to render its screen, tailored to who is asking
    (host, alive player, eliminated spectator). Replaces polling several endpoints."""
    room = get_room_or_404(room_name)
    if not room:
        return jsonify({'error': 'Room not found or expired', 'closed': True}), 404

    is_host = _is_host(room_name, room)
    with lock:
        if room.get('phase') == 'night':
            _auto_advance_until_valid(room)

        requester = _get_requesting_player(room)
        if requester and not any(p['name'] == requester for p in room.get('players', [])):
            requester = None
        eliminated = list(room.get('eliminated_players', []))
        assignments = room.get('assignments', {}) or {}
        game_started = bool(room.get('game_started'))
        interactive = bool(room.get('interactive_mode', True))
        phase = room.get('phase', 'lobby') if game_started else 'lobby'

        info = _current_night_step(room).get('info') if phase == 'night' else None
        data = {
            'room': room_name,
            'rev': room.get('rev', 0),
            'buzz': room.get('buzz', 0),
            'interactive': interactive,
            'game_started': game_started,
            'phase': phase,
            'night_no': room.get('night_no', 0),
            'night_step': ({'name': info['name'], 'label': STEP_LABELS.get(info['name'], info['name'].title())} if info else None),
            'game_over': bool(room.get('game_over')),
            'winner': room.get('winner'),
            'players': [{'name': p['name'], 'alive': p['name'] not in eliminated} for p in room.get('players', [])],
            'roles_total': sum(int(r.get('count', 0)) for r in room.get('roles', [])),
            'password_required': room.get('player_password') is not None,
            'last_night': room.get('last_night_events') or {'killed': [], 'muted': None},
            'last_day': room.get('last_day_events') or {},
            'is_host': is_host,
        }

        voting = room.get('voting') or {}
        data['voting'] = {
            'active': bool(voting.get('active')),
            'current_voter': voting.get('current_voter'),
            'tally': dict(voting.get('tally', {}) or {}),
            'log': list(voting.get('votes_log', []) or []),
            'my_turn': bool(requester and voting.get('active') and voting.get('current_voter') == requester),
        }

        me = None
        if requester:
            role = assignments.get(requester) if game_started else None
            faction = _faction_of_player(room, requester) if role else ''
            me = {
                'name': requester,
                'alive': requester not in eliminated,
                'role': role,
                'faction': faction,
                'description': get_role_description(role) if role else '',
                'teammates': [],
                'action': _pending_action_for(room, requester),
                'report': (room.get('night_reports') or {}).get(requester),
                'suicide_choices': (room.get('pending_suicide') or {}).get(requester, {}).get('choices') if requester in (room.get('pending_suicide') or {}) else None,
            }
            if role and faction.lower() == 'mafia':
                me['teammates'] = [{'name': p, 'role': r} for p, r in assignments.items()
                                   if p != requester and _faction_of_player(room, p).lower() == 'mafia']
        data['me'] = me

        # Who acts right now (night) - names only shown to host; players just see the step label.
        # A host who is also playing gets the same view as a player unless they chose spoilers.
        spoiler_free = is_host and _host_spoiler_free(room)
        reveal_all = (is_host and not spoiler_free) or (me is not None and game_started and (not me['alive'] or bool(room.get('game_over'))))
        if reveal_all and game_started:
            data['assignments'] = [{'name': p['name'], 'role': assignments.get(p['name']),
                                    'faction': _faction_of_player(room, p['name']),
                                    'alive': p['name'] not in eliminated} for p in room.get('players', [])
                                   if p['name'] in assignments]

        if is_host:
            na = room.get('night_actions', {}) or {}
            steps = _night_steps_overview(room) if phase == 'night' else []
            if spoiler_free:
                steps = [dict(st, actor=None, choice=None) for st in steps]
            data['host'] = {
                'roles': list(room.get('roles', [])),
                'password_set': room.get('player_password') is not None,
                'night_steps': steps,
                'night_complete': phase == 'night' and all((s['done'] or not s['present']) for s in _night_steps_overview(room)),
                'mafia_chooser': None if spoiler_free else na.get('mafia_final_chooser'),
                'pending_suicide': list((room.get('pending_suicide') or {}).keys()),
                'host_player': _host_player(room),
                'spoiler_free': spoiler_free,
                'spoilers_on': bool(_host_player(room) and room.get('host_spoilers')),
            }

    resp = jsonify(data)
    resp.headers['Cache-Control'] = 'no-store'
    return resp


@app.route('/api/rooms/<room_name>/events')
def api_room_events(room_name):
    """Server-sent events: pushes {rev, buzz} whenever the room changes so clients can
    refetch /state immediately (instead of polling every few seconds), and pushes the
    buzz counter so phones vibrate the moment a night action is completed."""
    room = get_room_or_404(room_name)
    if not room:
        return jsonify({'error': 'Room not found or expired'}), 404

    def stream():
        last = None
        started = time.time()
        last_beat = time.time()
        yield 'retry: 1500\n\n'
        while True:
            with lock:
                alive = rooms.get(room_name) is room
                cur = (room.get('rev', 0), room.get('buzz', 0))
            if not alive:
                yield 'data: ' + json.dumps({'closed': True}) + '\n\n'
                return
            if cur != last:
                last = cur
                yield 'data: ' + json.dumps({'rev': cur[0], 'buzz': cur[1]}) + '\n\n'
                last_beat = time.time()
            elif time.time() - last_beat > 15:
                yield ': ping\n\n'
                last_beat = time.time()
            # recycle long-lived connections so dead clients never pin a thread for long
            if time.time() - started > 300:
                return
            time.sleep(0.2)

    resp = Response(stream(), mimetype='text/event-stream')
    resp.headers['Cache-Control'] = 'no-cache'
    resp.headers['X-Accel-Buffering'] = 'no'
    return resp


@app.route('/api/rooms/<room_name>/roles/set', methods=['POST'])
def api_set_roles(room_name):
    """Host-only: replace the room's role list in one request (JSON {roles:[{name,count,faction}]})."""
    room = get_room_or_404(room_name)
    if not room:
        return jsonify({'error': 'Room not found or expired'}), 404
    if not _is_host(room_name, room):
        return jsonify({'error': 'Unauthorized'}), 403
    payload = request.get_json(silent=True) or {}
    cleaned = []
    for r in payload.get('roles', []) or []:
        try:
            name = ' '.join(str(r.get('name', '')).split())[:40]
            count = int(r.get('count', 0))
        except (TypeError, ValueError, AttributeError):
            continue
        if not name or count < 1:
            continue
        faction = str(r.get('faction') or '').strip()[:20]
        cleaned.append({'name': name, 'count': min(count, 50), 'faction': faction})
    with lock:
        if room.get('game_started'):
            return jsonify({'error': 'Roles are locked while a game is running - restart the game to change them'}), 400
        room['roles'] = cleaned
    return jsonify({'success': True, 'roles': cleaned})


@app.route('/api/factions', methods=['GET'])
def api_factions():
    return jsonify({'factions': factions_map})

@app.route('/api/rooms/<room_name>/roles/<int:index>', methods=['DELETE'])
def api_remove_role(room_name, index):
    room = get_room_or_404(room_name)
    if not room:
        return jsonify({'error': 'Room not found or expired'}), 404

    host_token = request.cookies.get('host_token')
    host_room = request.cookies.get('host_room')
    if not host_token or host_room != room_name or host_token != room.get('host_token'):
        return jsonify({'error': 'Unauthorized'}), 403

    with lock:
        if 0 <= index < len(room['roles']):
            room['roles'].pop(index)
            return jsonify({'success': True})

    return jsonify({'error': 'Invalid role index'}), 400

@app.route('/api/rooms/<room_name>/assign', methods=['POST'])
def api_assign_roles(room_name):
    import random
    room = get_room_or_404(room_name)
    if not room:
        return jsonify({'error': 'Room not found or expired'}), 404

    host_token = request.cookies.get('host_token')
    host_room = request.cookies.get('host_room')
    if not host_token or host_room != room_name or host_token != room.get('host_token'):
        return jsonify({'error': 'Unauthorized'}), 403

    with lock:
        total_roles = sum(r['count'] for r in room['roles'])
        if total_roles != len(room['players']):
            return jsonify({'error': f'Total roles ({total_roles}) must equal number of players ({len(room["players"])})'}), 400

        role_list = []
        for role in room['roles']:
            role_list.extend([role['name']] * role['count'])

        random.shuffle(role_list)
        player_names = [p['name'] for p in room['players']]

        room['assignments'].clear()
        for i, player_name in enumerate(player_names):
            room['assignments'][player_name] = role_list[i]

        # populate assignment_factions mapping per player
        room['assignment_factions'] = {}
        # build a quick role->faction map from room['roles'] if present
        role_to_faction = {r['name']: r.get('faction', '') for r in room.get('roles', [])}
        for player_name, role_assigned in room['assignments'].items():
            faction = role_to_faction.get(role_assigned) or get_faction_for_role(role_assigned) or ''
            room['assignment_factions'][player_name] = faction

        room['game_started'] = True
        # a new deal is a new secret: a playing host is spoiler-free again
        room['host_spoilers'] = False

    return jsonify({'success': True})

@app.route('/api/rooms/<room_name>/reset', methods=['POST'])
def api_reset(room_name):
    room = get_room_or_404(room_name)
    if not room:
        return jsonify({'error': 'Room not found or expired'}), 404

    host_token = request.cookies.get('host_token')
    host_room = request.cookies.get('host_room')
    if not host_token or host_room != room_name or host_token != room.get('host_token'):
        return jsonify({'error': 'Unauthorized'}), 403

    with lock:
        room['players'].clear()
        room['roles'].clear()
        room['assignments'].clear()
        room['assignment_factions'] = {}
        room['game_started'] = False
        room['player_password'] = None
        room['eliminated_players'] = []  # Add this line

    return jsonify({'success': True})


@app.route('/api/rooms/<room_name>/restart', methods=['POST'])
def api_restart(room_name):
    """Restart the game but keep players and roles. Clears assignments and eliminated players and marks game not started.
    Only host may perform this action.
    """
    room = get_room_or_404(room_name)
    if not room:
        return jsonify({'error': 'Room not found or expired'}), 404

    host_token = request.cookies.get('host_token')
    host_room = request.cookies.get('host_room')
    if not host_token or host_room != room_name or host_token != room.get('host_token'):
        return jsonify({'error': 'Unauthorized'}), 403

    with lock:
        # Keep players and roles intact; clear assignments and per-game ephemeral state but keep players and roles
        # Capture eliminated players so we can notify them (spectators) before clearing the list
        eliminated_before = list(room.get('eliminated_players', []))
        room['assignments'].clear()
        room['eliminated_players'] = []
        room['assignment_factions'] = {}
        room['game_started'] = False
        room['host_spoilers'] = False
        # reset phase and night-related state
        room['phase'] = 'lobby'
        room['game_over'] = False
        room['winner'] = None
        # remove/clear night-specific containers so a fresh night can be started cleanly
        room.pop('night_actions', None)
        room.pop('night_reports', None)
        room.pop('last_night_events', None)
        room.pop('last_day_events', None)
        room.pop('night_step', None)
        room['night_no'] = 0
        room['voting'] = {}
        room['pending_suicide'] = {}

        # If there were eliminated spectators, push a server 'kick' chat message for each so
        # their waiting-room page can detect it and redirect them back to the lobby/home page.
        if eliminated_before:
            # ensure chat containers exist
            room.setdefault('chat', [])
            if 'chat_next_id' not in room:
                room['chat_next_id'] = 1
            if 'chat_colors' not in room:
                room['chat_colors'] = {}
            # ensure a color for server/system messages
            if 'Server' not in room['chat_colors']:
                room['chat_colors']['Server'] = 'hsl(210,20%,70%)'

            for p in eliminated_before:
                # legacy/compat message (kick) kept for older clients
                mid = room.get('chat_next_id', 1)
                room['chat_next_id'] = mid + 1
                msg = {
                    'id': mid,
                    'sender': 'Server',
                    'text': f'Returning eliminated players to lobby: {p}',
                    'ts': int(time.time()),
                    'client_id': None,
                    'color': room['chat_colors'].get('Server'),
                    # extra metadata that client-side SSE handlers look for
                    'type': 'kick',
                    'target': p
                }
                room['chat'].append(msg)
                # Add an explicit, dedicated return-to-lobby system message so clients
                # can reliably detect a restart action. This is more descriptive and
                # future-proof than reusing 'kick'.
                mid2 = room.get('chat_next_id', 1)
                room['chat_next_id'] = mid2 + 1
                return_msg = {
                    'id': mid2,
                    'sender': 'Server',
                    'text': f'Please return to the lobby: {p}',
                    'ts': int(time.time()),
                    'client_id': None,
                    'color': room['chat_colors'].get('Server'),
                    'type': 'return',
                    'code': 'restart',
                    'target': p
                }
                room['chat'].append(return_msg)
            # trim chat history
            if len(room['chat']) > 1000:
                room['chat'] = room['chat'][-1000:]

    return jsonify({'success': True})

@app.route('/api/rooms/<room_name>/reset-roles', methods=['POST'])
def api_reset_roles(room_name):
    room = get_room_or_404(room_name)
    if not room:
        return jsonify({'error': 'Room not found or expired'}), 404

    host_token = request.cookies.get('host_token')
    host_room = request.cookies.get('host_room')
    if not host_token or host_room != room_name or host_token != room.get('host_token'):
        return jsonify({'error': 'Unauthorized'}), 403

    with lock:
        room['roles'].clear()
        room['assignments'].clear()
        room['game_started'] = False

    return jsonify({'success': True})

@app.route('/leave', methods=['POST'])
def leave():
    """Player leaves their room. Identified by session (token/device), falling back to
    the submitted player_name/room_name for older pages."""
    room_name, room, player = _find_player_session()
    if not player:
        room_name = request.form.get('room_name') or request.cookies.get('room_name')
        pname = request.form.get('player_name')
        with lock:
            room = rooms.get(room_name) if room_name else None
            if room and pname:
                player = next((p for p in room['players'] if p['name'] == pname and p.get('device_id') == get_device_id()), None)

    if player and room:
        with lock:
            pname = player['name']
            room['players'][:] = [p for p in room['players'] if p is not player]
            room['assignments'].pop(pname, None)
            if pname in room.get('eliminated_players', []):
                room['eliminated_players'].remove(pname)
            _bump_rev(room)

    response = make_response(redirect(url_for('home')))
    return clear_player_cookies(response)

# ----------------- Web Push endpoints (host only) -----------------
@app.route('/sw.js')
def service_worker():
    """Serve the service worker from the site root so its scope covers /host/<room>
    (a worker under /static/ could only control /static/ pages and receive no pushes for them)."""
    resp = send_from_directory(app.static_folder, 'sw.js', mimetype='application/javascript')
    resp.headers['Cache-Control'] = 'no-cache'
    resp.headers['Service-Worker-Allowed'] = '/'
    return resp


@app.route('/api/push/key', methods=['GET'])
def api_push_key():
    return jsonify({'enabled': _push_enabled(), 'publicKey': _vapid_public_b64 if _push_enabled() else None})


@app.route('/api/rooms/<room_name>/push-subscribe', methods=['POST'])
def api_push_subscribe(room_name):
    """Host registers (or removes, with {"unsubscribe": true}) a Web Push subscription."""
    room = get_room_or_404(room_name)
    if not room:
        return jsonify({'error': 'Room not found or expired'}), 404
    if not _is_host(room_name, room):
        return jsonify({'error': 'Only the host can enable night alerts'}), 403
    if not _push_enabled():
        return jsonify({'error': 'Push notifications are not configured on this server'}), 503
    data = request.get_json(silent=True) or {}
    sub = data.get('subscription') or {}
    endpoint = sub.get('endpoint') if isinstance(sub, dict) else None
    keys = sub.get('keys') if isinstance(sub, dict) else None
    if not endpoint or not isinstance(endpoint, str) or not endpoint.startswith('https://') \
            or not isinstance(keys, dict) or not keys.get('p256dh') or not keys.get('auth'):
        return jsonify({'error': 'Invalid subscription'}), 400
    with lock:
        subs = room.setdefault('push_subs', {})
        if data.get('unsubscribe'):
            subs.pop(endpoint, None)
        else:
            subs[endpoint] = {
                'sub': {'endpoint': endpoint, 'keys': {'p256dh': keys['p256dh'], 'auth': keys['auth']}},
                # Apple requires a contact URI in the VAPID "sub" claim; use this site's URL
                'subject': request.host_url.rstrip('/').replace('http://', 'https://', 1),
            }
            # keep the newest few devices only
            while len(subs) > 5:
                subs.pop(next(iter(subs)))
        count = len(subs)
    return jsonify({'success': True, 'devices': count})


@app.route('/api/rooms/<room_name>/push-test', methods=['POST'])
def api_push_test(room_name):
    room = get_room_or_404(room_name)
    if not room:
        return jsonify({'error': 'Room not found or expired'}), 404
    if not _is_host(room_name, room):
        return jsonify({'error': 'Only the host can send a test alert'}), 403
    with lock:
        n = len(room.get('push_subs') or {})
        _send_host_push(room_name, room, {
            'title': '\u2713 Night alerts are on',
            'body': 'This is how a finished night action will look.',
            'url': url_for('host_dashboard', room_name=room_name),
            'tag': f'test-{room_name}-{int(time.time())}',
        })
    return jsonify({'success': True, 'devices': n})


@app.route("/healthz")
def health():
    return "ok", 200

@app.route('/api/rooms/<room_name>/debug', methods=['GET'])
def api_debug(room_name):
    room = get_room_or_404(room_name)
    if not room:
        return jsonify({'error': 'Room not found or expired'}), 404
    if not (_is_host(room_name, room) or _is_admin_request()):
        return jsonify({'error': 'Unauthorized'}), 403

    with lock:
        data = {
            'players': [{'name': p['name'], 'device_id': p.get('device_id')} for p in room['players']],
            'roles': room['roles'],
            'assignments': room['assignments'],
            'game_started': room['game_started'],
            'password_set': room.get('player_password') is not None,
            'role_descriptions_loaded': len(roles_data),
            'eliminated_players': room.get('eliminated_players', [])  # Add this line
        }
    return jsonify(data)


@app.route('/api/rooms/<room_name>/chat', methods=['GET', 'POST'])
def api_room_chat(room_name):
    """Simple in-memory chat for spectators in a room.
    GET returns recent messages. POST accepts 'message' and adds it with the sender name determined from device cookie.
    """
    room = get_room_or_404(room_name)
    if not room:
        return jsonify({'error': 'Room not found or expired'}), 404

    # Ensure chat list exists
    with lock:
        if 'chat' not in room:
            room['chat'] = []

    if request.method == 'GET':
        # return last 200 messages
        with lock:
            msgs = room.get('chat', [])[-200:]
        return jsonify({'messages': msgs})

    # POST: add message
    # Identify sender primarily by player_name cookie (if present and valid), otherwise fall back to device mapping
    sender = request.cookies.get('player_name')
    with lock:
        if sender and any(p['name'] == sender for p in room.get('players', [])):
            pass
        else:
            # fallback: device id mapping
            device_id = get_device_id()
            sender = None
            for p in room.get('players', []):
                if p.get('device_id') == device_id:
                    sender = p['name']
                    break

    # If still no sender, allow the host (authenticated via host_token cookie) to post as 'Moderator'
    if not sender:
        host_token = request.cookies.get('host_token')
        host_room = request.cookies.get('host_room')
        if host_token and host_room == room_name and host_token == room.get('host_token'):
            sender = 'Moderator'

    if not sender:
        return jsonify({'error': 'Unauthorized - must be a player in the room or the host to post chat'}), 403

    text = request.form.get('message', '').strip()
    if not text:
        return jsonify({'error': 'Message required'}), 400

    # sanitize length
    if len(text) > 800:
        text = text[:800]

    import time
    # Accept optional client_id for deduping optimistic messages from clients
    client_id = request.form.get('client_id')

    with lock:
        # assign unique server id for the message
        mid = room.get('chat_next_id', 1)
        room['chat_next_id'] = mid + 1

        # assign or ensure a color exists for this sender
        if 'chat_colors' not in room:
            room['chat_colors'] = {}
        if sender not in room['chat_colors']:
            # Prefer to pop a hue from the room-specific shuffled high-contrast palette
            hue = None
            if room.get('chat_palette') and len(room.get('chat_palette')):
                hue = room['chat_palette'].pop(0)
            # If palette exhausted or missing, fall back to deterministic hue
            if hue is None:
                h = 0
                for ch in sender:
                    h = (h * 31 + ord(ch)) % 360
                hue = h
            room['chat_colors'][sender] = f'hsl({hue},85%,45%)'

        msg = {'id': mid, 'sender': sender, 'text': text, 'ts': int(time.time()), 'client_id': client_id, 'color': room['chat_colors'][sender]}
        room.setdefault('chat', []).append(msg)
        # cap chat history
        if len(room['chat']) > 1000:
            room['chat'] = room['chat'][-1000:]

    print(f"[CHAT] room={room_name} sender={sender} id={msg.get('id')} text={text}")
    return jsonify({'success': True, 'message': msg})


@app.route('/api/rooms/<room_name>/chat/stream')
def api_room_chat_stream(room_name):
    room = get_room_or_404(room_name)
    if not room:
        return jsonify({'error': 'Room not found or expired'}), 404

    def event_stream():
        import time, json
        last_index = 0
        with lock:
            msgs = room.get('chat', [])
            # send full backlog on connect (bounded)
            backlog = msgs[-200:]
        if backlog:
            yield 'data: ' + json.dumps({'messages': backlog}) + '\n\n'
            last_index = len(msgs)
        else:
            last_index = len(msgs)

        # keep connection open, push new messages as they arrive
        while True:
            with lock:
                msgs = room.get('chat', [])
                if len(msgs) > last_index:
                    for m in msgs[last_index:]:
                        yield 'data: ' + json.dumps({'message': m}) + '\n\n'
                    last_index = len(msgs)
            # heartbeat to keep the connection alive
            yield ': heartbeat\n\n'
            time.sleep(0.5)

    return Response(event_stream(), mimetype='text/event-stream')


@app.route('/api/rooms/<room_name>/voting/stream')
def api_room_voting_stream(room_name):
    room = get_room_or_404(room_name)
    if not room:
        return jsonify({'error': 'Room not found or expired'}), 404

    def voting_stream():
        import time, json
        # send initial voting snapshot if present
        last_version = room.get('voting_version', 0)
        with lock:
            v = room.get('voting') or {}
            payload = {'voting': {
                'active': bool(v.get('active')),
                'current_voter': v.get('current_voter'),
                'votes_log': list(v.get('votes_log', [])),
                'tally': dict(v.get('tally', {})),
                'version': room.get('voting_version', 0)
            }}
        yield 'data: ' + json.dumps(payload) + '\n\n'

        # stream updates as voting_version increments
        while True:
            with lock:
                cur_version = room.get('voting_version', 0)
                if cur_version != last_version:
                    v2 = room.get('voting') or {}
                    payload2 = {'voting': {
                        'active': bool(v2.get('active')),
                        'current_voter': v2.get('current_voter'),
                        'votes_log': list(v2.get('votes_log', [])),
                        'tally': dict(v2.get('tally', {})),
                        'version': cur_version
                    }}
                    last_version = cur_version
                    yield 'data: ' + json.dumps(payload2) + '\n\n'
            # heartbeat
            yield ': heartbeat\n\n'
            time.sleep(0.5)

    return Response(voting_stream(), mimetype='text/event-stream')

# Add endpoint to reload role descriptions
@app.route("/api/reload-descriptions", methods=["POST"])
def api_reload_descriptions():
    load_roles_data()
    return jsonify({"success": True, "descriptions_loaded": len(roles_data)})

# Add endpoint to kill a player
@app.route('/api/rooms/<room_name>/kill-player', methods=['POST'])
def api_kill_player(room_name):
    room = get_room_or_404(room_name)
    if not room:
        return jsonify({'error': 'Room not found or expired'}), 404

    # Only host may kill players
    host_token = request.cookies.get('host_token')
    host_room = request.cookies.get('host_room')
    if not host_token or host_room != room_name or host_token != room.get('host_token'):
        return jsonify({'error': 'Unauthorized'}), 403

    player_name = request.form.get('player_name', '').strip()
    
    if not player_name:
        return jsonify({'error': 'Player name is required'}), 400

    with lock:
        # Check if game has started
        if not room.get('game_started', False):
            return jsonify({'error': 'Game has not started yet'}), 400
        
        # Check if player exists in the room
        player_exists = any(p['name'] == player_name for p in room['players'])
        if not player_exists:
            return jsonify({'error': 'Player not found in room'}), 404
        
        # Initialize eliminated_players list if it doesn't exist
        if 'eliminated_players' not in room:
            room['eliminated_players'] = []
        
        # Check if player is already eliminated
        if player_name in room['eliminated_players']:
            return jsonify({'error': 'Player is already eliminated'}), 400
        
        # Add player to eliminated list
        room['eliminated_players'].append(player_name)

        # check win condition after host elimination and set finished state if applicable
        try:
            winner = _check_win_condition(room)
            if winner:
                room['game_over'] = True
                room['winner'] = winner
                room['phase'] = 'finished'
        except Exception:
            # non-fatal if win check fails
            pass

    return jsonify({'success': True, 'message': f'{player_name} has been eliminated'})


@app.route('/api/rooms/<room_name>/host-join', methods=['POST'])
def api_host_join(room_name):
    """Host-only: join your own room as a player from the host dashboard. Sets the player
    cookies on this browser, so the same app holds both the host and the player session."""
    room = get_room_or_404(room_name)
    if not room:
        return jsonify({'error': 'Room not found or expired'}), 404
    if not _is_host(room_name, room):
        return jsonify({'error': 'Unauthorized'}), 403
    name = ' '.join(request.form.get('name', '').split())[:30]
    if not name:
        return jsonify({'error': 'Please enter your name'}), 400
    if name.lower() == 'moderator':
        return jsonify({'error': 'Please pick a different name'}), 400

    _, _, existing = _find_player_session()
    with lock:
        if existing is not None and any(p is existing for p in room['players']):
            # this browser already plays in this room (e.g. joined via the link before)
            player = existing
        else:
            hp = _host_player(room)
            if hp:
                return jsonify({'error': f'You are already playing as {hp}'}), 400
            if room.get('game_started'):
                return jsonify({'error': 'A game is in progress - join after it ends, or restart the game'}), 400
            if any(p['name'].lower() == name.lower() for p in room['players']):
                return jsonify({'error': f'"{name}" is already taken in this room - try another name'}), 400
            player = {'name': name, 'device_id': get_device_id()}
            _ensure_player_token(player)
            room['players'].append(player)
            _assign_chat_color_for_player(room, name)
        room['host_player'] = player['name']
        room['host_spoilers'] = False
    resp = jsonify({'success': True, 'name': player['name'], 'token': player['token']})
    return set_player_cookies(resp, room_name, player)


@app.route('/api/rooms/<room_name>/host-spoilers', methods=['POST'])
def api_host_spoilers(room_name):
    """Host-only: a playing host chooses to see (show=true) or hide (show=false) all roles."""
    room = get_room_or_404(room_name)
    if not room:
        return jsonify({'error': 'Room not found or expired'}), 404
    if not _is_host(room_name, room):
        return jsonify({'error': 'Unauthorized'}), 403
    show = str(request.form.get('show', '')).lower() in ('1', 'true', 'yes', 'on')
    with lock:
        room['host_spoilers'] = show
    return jsonify({'success': True, 'spoilers_on': show})


@app.route('/api/rooms/<room_name>/kick-player', methods=['POST'])
def api_kick_player(room_name):
    """Host-only: remove a player from the room so they must rejoin.
    This is intended for lobby management (kicking a misbehaving player)."""
    room = get_room_or_404(room_name)
    if not room:
        return jsonify({'error': 'Room not found or expired'}), 404

    # Only host may kick players
    host_token = request.cookies.get('host_token')
    host_room = request.cookies.get('host_room')
    if not host_token or host_room != room_name or host_token != room.get('host_token'):
        return jsonify({'error': 'Unauthorized'}), 403

    player_name = request.form.get('player_name', '').strip()
    if not player_name:
        return jsonify({'error': 'Player name is required'}), 400

    with lock:
        # ensure players list exists
        if 'players' not in room:
            room['players'] = []

        # find and remove the player entry(s)
        before = len(room['players'])
        room['players'][:] = [p for p in room['players'] if p['name'] != player_name]
        after = len(room['players'])

        if before == after:
            return jsonify({'error': 'Player not found in room'}), 404

        # Remove assignments, eliminated status and any per-player state
        room['assignments'].pop(player_name, None)
        if 'eliminated_players' in room and player_name in room['eliminated_players']:
            room['eliminated_players'].remove(player_name)
        # Optionally free up chat color mapping for that player so a new player can get it
        if 'chat_colors' in room and player_name in room['chat_colors']:
            room['chat_colors'].pop(player_name, None)

        # Notify via chat stream so connected clients can react (e.g., kicked client clears cookies)
        try:
            import time
            if 'chat' not in room:
                room['chat'] = []
            mid = room.get('chat_next_id', 1)
            room['chat_next_id'] = mid + 1
            kick_msg = {
                'id': mid,
                'sender': 'SYSTEM',
                'text': f'Player {player_name} was kicked by host',
                'ts': int(time.time()),
                'type': 'kick',
                'target': player_name,
                'color': 'hsl(0,0%,50%)'
            }
            room.setdefault('chat', []).append(kick_msg)
            if len(room['chat']) > 1000:
                room['chat'] = room['chat'][-1000:]
        except Exception:
            # non-fatal if notification fails
            pass
    print(f"[KICK] room={room_name} kicked={player_name}")
    # If browser form submission, redirect back to admin dashboard for better UX
    accept = request.headers.get('Accept', '')
    wants_html = ('text/html' in accept) or ('application/json' not in accept)
    if wants_html:
        return redirect(url_for('admin_dashboard'))

    return jsonify({'success': True, 'message': f'{player_name} has been kicked from the room'})

@app.route('/static/<filename>')
def static_files(filename):
    return send_from_directory('static', filename)


def _static_max_age(filename):
    # versioned URLs (?v=...) never change, so phones can cache them for a long time
    if filename and filename.endswith('sw.js'):
        return 0
    try:
        if request.args.get('v'):
            return 31536000
    except RuntimeError:
        pass
    return 3600


app.get_send_file_max_age = _static_max_age


def _compute_asset_version():
    try:
        base = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'static')
        return str(int(max(os.path.getmtime(os.path.join(base, f)) for f in ('app.css', 'app.js'))))
    except OSError:
        return str(int(time.time()))


ASSET_VERSION = _compute_asset_version()


@app.context_processor
def inject_asset_version():
    return {'asset_v': ASSET_VERSION}


@app.route('/role_descriptions.json', methods=['GET'])
def serve_role_descriptions():
    # For frontend compatibility return a mapping of roleName -> description
    flat = {}
    for name, info in roles_data.items():
        if isinstance(info, dict):
            flat[name] = info.get('description', '')
        else:
            # fallback: if roles_data stored as description string
            flat[name] = str(info)
    return jsonify(flat)


@app.route('/watch/<room_name>', methods=['GET'])
def watch_room(room_name):
    """Legacy spectator URL - the unified player screen handles spectating."""
    return redirect(url_for('play'))
# ----------------- Startup helpers -----------------
def find_free_port(preferred=5051):
    import socket
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        try:
            s.bind(("", preferred))
            return preferred
        except OSError:
            s.bind(("", 0))
            return s.getsockname()[1]

if __name__ == "__main__":
    # If running under the test harness, don't start the dev server here.
    # Tests should set PYTEST_RUNNING=1 in the environment to indicate this.
    if os.environ.get('PYTEST_RUNNING'):
        print("Detected PYTEST_RUNNING environment; skipping app.run() to allow test import")
    else:
        port = int(os.environ.get("PORT", 5051))
        print(f"Starting Mafia server on port {port}")
        app.run(host="0.0.0.0", port=port, debug=False)  # debug=False for production
