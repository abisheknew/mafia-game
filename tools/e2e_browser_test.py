#!/usr/bin/env python3
"""End-to-end browser test: one host + five phones play a full interactive game.

Checks the live updates, the double vibration on every completed night action (on every
phone and the host), and that a player who closes the browser comes straight back to
their player screen.

Needs: pip install playwright && playwright install chromium (or a local Chrome).
Run the server first:  PORT=5051 python mafia.py
Then:                  python tools/e2e_browser_test.py [--shots DIR]
"""
import argparse
import json
import os
import sys
import time

from playwright.sync_api import sync_playwright, expect

BASE = os.environ.get('BASE_URL', 'http://127.0.0.1:5051')
ROOM = f'e2e-{int(time.time()) % 100000}'
PLAYERS = ['Ana', 'Ben', 'Cara', 'Dev', 'Eli']
ROLES = ['Mafia', 'Doctor', 'Cop', 'Villager', 'Villager']

# Record vibration calls instead of vibrating
VIBRATE_SPY = """
  window.__vib = [];
  Object.defineProperty(navigator, 'vibrate', { configurable: true, value: (p) => { window.__vib.push(p); return true; } });
"""

errors = []


def log(*a):
    print('[e2e]', *a, flush=True)


def watch(page, label):
    page.on('pageerror', lambda e: errors.append(f'{label}: pageerror {e}'))
    page.on('console', lambda m: m.type == 'error' and errors.append(f'{label}: console {m.text}'))


def vib(page):
    return page.evaluate('window.__vib.length')


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--shots', default=None, help='directory for screenshots')
    ap.add_argument('--chrome', default=os.environ.get('CHROME_PATH', '/usr/bin/google-chrome'))
    args = ap.parse_args()
    shots = args.shots
    if shots:
        os.makedirs(shots, exist_ok=True)

    def shot(page, name):
        if shots:
            page.screenshot(path=os.path.join(shots, name + '.png'), full_page=True)

    with sync_playwright() as pw:
        launch = {'headless': True}
        if args.chrome and os.path.exists(args.chrome):
            launch['executable_path'] = args.chrome
        browser = pw.chromium.launch(**launch)
        phone = dict(viewport={'width': 390, 'height': 844}, device_scale_factor=2, is_mobile=True, has_touch=True)

        # ---------------- host creates the room ----------------
        hctx = browser.new_context(viewport={'width': 1280, 'height': 900})
        hctx.add_init_script(VIBRATE_SPY)
        host = hctx.new_page(); watch(host, 'host')
        host.goto(BASE + '/')
        shot(host, '01_home_desktop')
        host.click('a.btn:has-text("Create a room")')
        host.fill('#room_name', ROOM)
        host.click('button:has-text("Create room")')
        host.wait_for_url(f'**/host/{ROOM}')
        expect(host.locator('text=Invite players').first).to_be_visible()
        shot(host, '02_host_lobby_empty')
        log('host created room', ROOM)

        # ---------------- players join ----------------
        pages, ctxs = {}, {}
        for i, name in enumerate(PLAYERS):
            ctx = browser.new_context(**phone)
            ctx.add_init_script(VIBRATE_SPY)
            p = ctx.new_page(); watch(p, name)
            p.goto(f'{BASE}/room/{ROOM}')
            if i == 0:
                shot(p, '03_join_phone')
            p.fill('#name', name)
            p.click('#joinBtn')
            p.wait_for_url('**/play')
            expect(p.locator(f'text=You\'re in, {name}!')).to_be_visible()
            pages[name], ctxs[name] = p, ctx
        log('players joined')
        # host list updates live (no reload)
        expect(host.locator('.list-item')).to_have_count(len(PLAYERS), timeout=5000)
        expect(pages['Ana'].locator('.chip')).to_have_count(len(PLAYERS), timeout=5000)
        shot(pages['Ana'], '04_player_lobby')

        # ---------------- host sets up roles ----------------
        for r in ROLES:
            host.click(f'.pool button[data-add="{r}"]')
        expect(host.locator('text=Roles match players')).to_be_visible()
        expect(host.locator('[data-deal]')).to_be_enabled()
        time.sleep(0.6)  # debounced role sync
        expect(pages['Ben'].locator('text=5 roles set')).to_be_visible(timeout=5000)
        shot(host, '05_host_lobby_ready')

        host.click('[data-deal]')
        expect(host.locator('text=Everyone has a role')).to_be_visible(timeout=5000)
        shot(host, '06_host_dealt')
        roles = {a['name']: a['role'] for a in host.evaluate(f"fetch('/api/rooms/{ROOM}/state').then(r=>r.json())")['assignments']}
        log('roles', roles)
        by_role = {}
        for n, r in roles.items():
            by_role.setdefault(r, []).append(n)
        mafia, doctor, cop = by_role['Mafia'][0], by_role['Doctor'][0], by_role['Cop'][0]
        villagers = by_role['Villager']

        # role card: covered until tapped
        p = pages[doctor]
        card = p.locator('#roleCard')
        expect(card).to_be_visible(timeout=5000)
        expect(p.locator('#roleCard .cover')).to_contain_text('Tap to see your role')
        shot(p, '07_player_role_hidden')
        card.click()
        expect(p.locator('#roleCard.revealed .role-name')).to_have_text('Doctor')
        shot(p, '08_player_role_revealed')

        # ---------------- night 1 ----------------
        all_pages = [host] + list(pages.values())
        base_vib = {id(pg): vib(pg) for pg in all_pages}

        host.click('[data-start]')
        expect(host.locator('text=Mafia, wake up')).to_be_visible(timeout=5000)
        mp = pages[mafia]
        expect(mp.locator('.sheet h2')).to_have_text('Who does the Mafia kill?', timeout=5000)
        shot(mp, '09_mafia_action_sheet')
        expect(pages[villagers[0]].locator('text=Eyes closed')).to_be_visible()
        shot(pages[villagers[0]], '10_villager_night')
        shot(host, '11_host_night')

        def act(name, target_label):
            pg = pages[name]
            pg.wait_for_selector('.sheet .choice', timeout=5000)
            if target_label is None:
                pg.click('.sheet .choice.none')
            else:
                pg.click(f'.sheet .choice[data-n="{target_label}"]')
            pg.click('.sheet [data-go]')

        def expect_buzz(n_expected, what):
            deadline = time.time() + 6
            while time.time() < deadline:
                counts = {pg: vib(pg) - base_vib[id(pg)] for pg in all_pages}
                if all(c >= n_expected for c in counts.values()):
                    break
                time.sleep(0.1)
            counts = [vib(pg) - base_vib[id(pg)] for pg in all_pages]
            assert all(c == n_expected for c in counts), f'buzz after {what}: {counts}'
            pattern = host.evaluate('window.__vib[window.__vib.length-1]')
            assert pattern == [200, 120, 200], pattern
            log(f'buzz OK after {what}: all {len(all_pages)} devices vibrated twice ({pattern})')

        victim = villagers[0]
        t0 = time.time()
        act(mafia, victim)
        expect_buzz(1, 'mafia kill')
        log(f'  buzz latency ~{time.time() - t0:.2f}s')

        expect(pages[cop].locator('.sheet h2')).to_have_text('Who do you investigate?', timeout=5000)
        act(cop, mafia)
        expect(pages[cop].locator('.sheet')).to_contain_text('Investigation result', timeout=5000)
        expect(pages[cop].locator('.sheet')).to_contain_text('Mafia')
        shot(pages[cop], '12_cop_result')
        pages[cop].click('.sheet [data-ok]')
        expect_buzz(2, 'cop check')

        expect(pages[doctor].locator('.sheet h2')).to_have_text('Who do you save?', timeout=5000)
        act(doctor, None)  # save no one
        expect_buzz(3, 'doctor (no save)')

        expect(host.locator('text=Everyone has acted')).to_be_visible(timeout=5000)
        shot(host, '13_host_night_complete')
        host.click('[data-day]')

        # ---------------- day 1 ----------------
        expect(host.locator(f'text={victim} was killed')).to_be_visible(timeout=5000)
        expect(pages[villagers[1]].locator(f'text={victim}').first).to_be_visible(timeout=5000)
        shot(pages[villagers[1]], '14_player_day')
        # the dead player becomes a spectator with all roles + chat
        dead = pages[victim]
        expect(dead.locator('text=You’ve been eliminated')).to_be_visible(timeout=5000)
        expect(dead.locator('text=Everyone\'s roles')).to_be_visible()
        dead.click('#chatDetails summary')
        dead.fill('[data-input]', 'boo from the afterlife')
        dead.press('[data-input]', 'Enter')
        expect(dead.locator('.chat-msg:has-text("boo from the afterlife")')).to_be_visible()
        shot(dead, '15_spectator')

        # voting: everyone alive votes for the mafia
        host.click('[data-vote-start]')
        alive = [n for n in PLAYERS if n != victim]
        for _ in range(len(alive)):
            voter = None
            deadline = time.time() + 6
            while time.time() < deadline and voter is None:
                for n in alive:
                    if pages[n].locator('.sheet h2:has-text("Who do you vote out?")').count():
                        voter = n
                        break
                time.sleep(0.1)
            assert voter, 'no one got the vote sheet'
            target = mafia if voter != mafia else [n for n in alive if n != mafia][0]
            if voter == alive[0]:
                shot(pages[voter], '16_vote_sheet')
            pages[voter].click(f'.sheet .choice[data-n="{target}"]')
            pages[voter].click('.sheet [data-go]')
            expect(pages[voter].locator('.sheet')).to_have_count(0, timeout=5000)
        expect(host.locator('text=Finished')).to_be_visible(timeout=5000)
        shot(host, '17_host_day_votes')

        host.click('[data-lynch]')
        expect(host.locator(f'.sheet .choice.selected[data-n="{mafia}"]')).to_be_visible()
        host.click('.sheet [data-go]')
        expect(host.locator('.status-card .headline')).to_have_text('The Villagers win', timeout=5000)
        for n in PLAYERS:
            expect(pages[n].locator('#statusBox .headline')).to_contain_text('The Villagers win', timeout=5000)
            expect(pages[n].locator('#phasePill')).to_have_text('Game over')
        shot(pages[doctor], '18_player_game_over')
        shot(host, '19_host_game_over')
        log('full game played: villagers win')

        # ---------------- session persistence ----------------
        name = cop
        state = ctxs[name].storage_state()
        ctxs[name].close()
        ctx2 = browser.new_context(storage_state=state, **phone)
        p2 = ctx2.new_page(); watch(p2, name + '-reopened')
        p2.goto(BASE + '/')
        p2.wait_for_url('**/play', timeout=5000)
        expect(p2.locator('#roomTitle')).to_have_text(ROOM)
        log('reopened browser -> straight to /play')

        # cookies wiped, only localStorage left -> auto-resume
        state_ls_only = dict(state); state_ls_only['cookies'] = []
        ctx3 = browser.new_context(storage_state=state_ls_only, **phone)
        p3 = ctx3.new_page(); watch(p3, name + '-ls-only')
        p3.goto(BASE + '/')
        p3.wait_for_url('**/play', timeout=8000)
        log('cookies cleared, localStorage only -> resumed to /play')

        # restored tab of the old join POST URL
        p3.goto(f'{BASE}/room/{ROOM}/join')
        p3.wait_for_url('**/play', timeout=5000)
        log('restored /join tab -> /play')

        # host restarts: players are back in the lobby without reloading
        host.click('[data-restart]')
        expect(pages[doctor].locator('text=Waiting for the host to deal roles')).to_be_visible(timeout=5000)
        log('restart -> players back in lobby live')

        # host screen on a phone
        hp_ctx = browser.new_context(storage_state=hctx.storage_state(), **phone)
        hp = hp_ctx.new_page(); watch(hp, 'host-phone')
        hp.goto(f'{BASE}/host/{ROOM}')
        expect(hp.locator('text=Roles match players')).to_be_visible(timeout=5000)
        shot(hp, '20_host_phone_lobby')
        home_ctx = browser.new_context(**phone)
        hm = home_ctx.new_page(); watch(hm, 'home-phone')
        hm.goto(BASE + '/')
        shot(hm, '21_home_phone')

        browser.close()

    if errors:
        print('\nBrowser errors:')
        for e in errors:
            print('  ', e)
        sys.exit(1)
    print('\nE2E PASSED')


if __name__ == '__main__':
    main()
