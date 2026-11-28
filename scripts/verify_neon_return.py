"""Verifica el regreso de Chaquetas a Render después de la renovación de Neon."""

import argparse
from contextlib import closing
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import time
from uuid import uuid4

import requests
from dotenv import dotenv_values


ROOT = Path(__file__).resolve().parents[1]
READY_URL = 'https://asistente-general-h3ph.onrender.com/readyz'
GUILD = '1423388693082935420'
BOT = '1444824969480769718'


def save(path, state):
    pending = path.with_suffix('.tmp')
    pending.write_text(json.dumps(state, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')
    pending.replace(path)


def ready():
    response = requests.get(READY_URL, timeout=30, headers={'Cache-Control': 'no-cache'})
    fields = ('ready', 'discord', 'database', 'tickets', 'commands', 'event_loop')
    return response.ok and all(response.json().get(key) is True for key in fields)


def ledger_status(path):
    with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)) as db:
        if db.execute('SELECT guild,bot FROM config').fetchone() != (int(GUILD), int(BOT)):
            raise ValueError('Alcance inesperado del libro de ventas')
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        return {
            'importada': bool('sale_handoff' in tables and db.execute('SELECT 1 FROM sale_handoff').fetchone()),
            'ventas_pendientes': db.execute('SELECT count(*) FROM sale_payments WHERE imported=0').fetchone()[0],
            'conflictos': db.execute('SELECT count(*) FROM sale_import_conflicts').fetchone()[0]
            if 'sale_import_conflicts' in tables else 0,
        }


def verify_ticket(report, state):
    with requests.Session() as bot:
        bot.headers['Authorization'] = 'Bot ' + dotenv_values(ROOT / '.env')['DISCORD_TOKEN']
        bot.headers['X-Audit-Log-Reason'] = 'Validacion privada autorizada del regreso de Chaquetas a Neon'

        def call(method, path, **kwargs):
            return bot.request(method, 'https://discord.com/api/v10' + path, timeout=15, **kwargs)

        def fetch(path):
            response = call('GET', path)
            response.raise_for_status()
            return response.json()

        if fetch('/users/@me')['id'] != BOT:
            raise ValueError('Discord devolvió otra identidad de bot')
        name = state.setdefault('ticket_name', 'ticket-qa-neon-' + uuid4().hex[:10])
        save(report, state)
        existing = [c for c in fetch('/guilds/' + GUILD + '/channels') if c['name'] == name]
        if len(existing) > 1:
            raise ValueError('Hay más de un canal de prueba con el mismo nombre')
        if existing:
            channel = existing[0]
        else:
            overwrites = [
                dict(id=GUILD, type=0, allow='0', deny='1024'),
                dict(id=BOT, type=1, allow=str(16 + 1024 + 2048 + 65536), deny='0'),
            ]
            created = call('POST', '/guilds/' + GUILD + '/channels',
                           json=dict(name=name, type=0, permission_overwrites=overwrites))
            created.raise_for_status()
            channel = created.json()
        cid = channel['id']
        state['ticket_id'] = cid
        save(report, state)
        try:
            def welcomes():
                return [message for message in fetch(f'/channels/{cid}/messages?limit=25')
                        if message['author']['id'] == BOT and any(
                            'Zona de Compras' in (embed.get('title') or '') for embed in message.get('embeds', []))]

            for _ in range(30):
                if welcomes():
                    time.sleep(12)
                    replies = welcomes()
                    state['bienvenidas'] = len(replies)
                    if len(replies) == 1:
                        state['bienvenida'] = replies[0]['id']
                        break
                    raise RuntimeError('La prueba no pudo confirmar una sola bienvenida de producción')
                time.sleep(3)
            else:
                raise RuntimeError('El ticket no recibió la bienvenida de producción')
        finally:
            current = fetch('/channels/' + cid)
            messages = fetch(f'/channels/{cid}/messages?limit=100')
            everyone = next((o for o in current['permission_overwrites'] if o['id'] == GUILD), {})
            if (current['id'] != cid or current['guild_id'] != GUILD or current['name'] != name
                    or not int(everyone.get('deny', '0')) & 1024
                    or len(messages) == 100 or any(not m['author'].get('bot') for m in messages)):
                raise RuntimeError('El canal de prueba requiere revisión antes de borrarlo')
            deleted = call('DELETE', '/channels/' + cid)
            deleted.raise_for_status()
            if call('GET', '/channels/' + cid).status_code != 404:
                raise RuntimeError('Discord no confirmó la limpieza de la prueba')
            state['prueba_limpia'] = True
            save(report, state)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--state', type=Path, required=True)
    parser.add_argument('--report', type=Path, required=True)
    parser.add_argument('--not-before', type=datetime.fromisoformat, required=True)
    args = parser.parse_args()
    now = datetime.now(timezone.utc)
    if args.not_before.tzinfo is None:
        parser.error('La fecha de renovación necesita zona horaria')
    if now < args.not_before:
        return 0
    report = json.loads(args.report.read_text(encoding='utf8')) if args.report.exists() else {}
    if report.get('recuperado'):
        return 0

    report['checked_at'] = now.isoformat()
    try:
        report['render_ready'] = ready()
        if report['render_ready'] and not (report.get('bienvenida') and report.get('prueba_limpia')):
            verify_ticket(args.report, report)
        report['historial'] = ledger_status(args.state)
        report['recuperado'] = bool(report['render_ready'] and report.get('bienvenida') and report.get('prueba_limpia')
                                   and report['historial']['importada'] and not report['historial']['ventas_pendientes'])
        report.pop('error', None)
    except (requests.RequestException, OSError, sqlite3.Error, ValueError, RuntimeError) as error:
        report['error'] = type(error).__name__ + (': ' + str(error) if type(error) is RuntimeError else '')
    save(args.report, report)
    return 0 if report.get('recuperado') else 1


if __name__ == '__main__':
    raise SystemExit(main())
