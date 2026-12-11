"""Registro atómico de comprobantes y entregas recuperables sobre el esquema existente."""

from decimal import Decimal
from uuid import uuid4

from receipts import PRICES, choose_roles, split_purchase
from payment_policy import current_payment, recorded_payment, CAMPAIGN_ID


SCHEMA = """
ALTER TABLE tickets ADD COLUMN IF NOT EXISTS conservar BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE tickets ADD COLUMN IF NOT EXISTS rangos_solicitados TEXT[];
ALTER TABLE pagos ADD COLUMN IF NOT EXISTS comprobante_hash TEXT;
ALTER TABLE pagos ADD COLUMN IF NOT EXISTS operacion_key TEXT;
ALTER TABLE pagos ADD COLUMN IF NOT EXISTS guild_id BIGINT;
ALTER TABLE pagos ADD COLUMN IF NOT EXISTS entrega_id TEXT;
ALTER TABLE pagos ADD COLUMN IF NOT EXISTS roles_asignados TEXT[];
ALTER TABLE pagos ADD COLUMN IF NOT EXISTS entrega_estado TEXT;
ALTER TABLE pagos ADD COLUMN IF NOT EXISTS entrega_intentos INTEGER NOT NULL DEFAULT 0;
ALTER TABLE pagos ADD COLUMN IF NOT EXISTS entrega_actualizada TIMESTAMPTZ;
ALTER TABLE pagos ADD COLUMN IF NOT EXISTS aviso_pendiente BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE pagos ADD COLUMN IF NOT EXISTS politica_precio TEXT;
CREATE UNIQUE INDEX IF NOT EXISTS pagos_comprobante_hash_unique
    ON pagos (comprobante_hash) WHERE comprobante_hash IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS pagos_operacion_key_unique
    ON pagos (operacion_key) WHERE operacion_key IS NOT NULL;
CREATE INDEX IF NOT EXISTS pagos_entrega_pendiente
    ON pagos (entrega_estado) WHERE entrega_estado IN ('preparado', 'reintentar');
"""


class PaymentStore:
    def __init__(self, pool):
        self.pool = pool

    async def initialize(self):
        async with self.pool.acquire(timeout=15) as conn:
            async with conn.transaction():
                await conn.execute(SCHEMA)

    async def known(self, digest):
        async with self.pool.acquire(timeout=10) as conn:
            return await conn.fetchrow("SELECT * FROM pagos WHERE comprobante_hash = $1", digest)

    async def summary(self, ticket_id, user_id):
        async with self.pool.acquire(timeout=10) as conn:
            rows = await conn.fetch("""SELECT entrega_estado,roles_asignados FROM pagos
                WHERE ticket_id=$1 AND user_id=$2 ORDER BY pago_id DESC""", ticket_id, user_id)
            wanted = await conn.fetchval("SELECT rangos_solicitados FROM tickets WHERE channel_id=$1", ticket_id)
        states = {row['entrega_estado'] for row in rows}
        if states & {'preparado','reintentar','manual'}:
            state = 'delivery_pending'
        elif 'pendiente' in states or (rows and wanted):
            state = 'receipt_pending'
        elif 'entregado' in states:
            state = 'delivered'
        else:
            state = 'unknown'
        return {'state': state, 'roles': list(dict.fromkeys(
            name for row in rows for name in (row['roles_asignados'] or []))),
            'pending_roles': list(wanted or [])}

    async def save(self, message, receipts, digests, suggestion=False):
        """No se asigna acceso antes de guardar. Los reenvíos no agregan ingresos."""
        if any(not current_payment(receipt.currency, receipt.method) for receipt in receipts):
            raise ValueError('Medio o moneda fuera de la política de cobro vigente')
        rows = []
        async with self.pool.acquire(timeout=10) as conn:
            async with conn.transaction():
                await conn.execute("SELECT pg_advisory_xact_lock($1)", message.channel.id)
                await conn.execute("INSERT INTO usuarios (user_id) VALUES ($1) ON CONFLICT DO NOTHING", message.author.id)
                for receipt in receipts:
                    row = await conn.fetchrow("""
                        INSERT INTO pagos (user_id, ticket_id, monto, moneda, concepto, metodo_pago,
                            comprobante_hash, operacion_key, guild_id, entrega_estado, entrega_actualizada, aviso_pendiente)
                        VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,CURRENT_TIMESTAMP,$11)
                        ON CONFLICT DO NOTHING RETURNING *
                    """, message.author.id, message.channel.id, receipt.amount, receipt.currency,
                        "Sugerencia" if suggestion else "Pendiente de rango", receipt.method,
                        digests[receipt.index], receipt.operation_key, message.guild.id,
                        "entregado" if suggestion else "pendiente", not suggestion)
                    if not row:
                        row = await conn.fetchrow("""SELECT * FROM pagos
                            WHERE comprobante_hash = $1 OR (operacion_key IS NOT NULL AND operacion_key = $2)
                            LIMIT 1""", digests[receipt.index], receipt.operation_key)
                    rows.append(row)
        return rows

    async def _remember(self, conn, ticket_id, user_id, desired, *, owned=(), replace_if_unpaid=False):
        ticket = await conn.fetchrow("SELECT rangos_solicitados FROM tickets WHERE channel_id=$1 FOR UPDATE", ticket_id)
        delivered = await conn.fetch("""SELECT roles_asignados FROM pagos
            WHERE ticket_id=$1 AND user_id=$2 AND entrega_estado='entregado'""", ticket_id, user_id)
        delivered_roles = {name for row in delivered for name in (row['roles_asignados'] or [])}
        excluded = delivered_roles | set(owned or ())
        existing = tuple((ticket['rangos_solicitados'] or ()) if ticket else ())
        if replace_if_unpaid and desired:
            has_unpaid = await conn.fetchval("""SELECT EXISTS(SELECT 1 FROM pagos
                WHERE ticket_id=$1 AND user_id=$2
                AND entrega_estado IN ('pendiente','preparado','reintentar','manual'))""", ticket_id, user_id)
            wanted = set(desired) if not has_unpaid else (set(existing) | set(desired))
        else:
            # "Oro" junto al segundo comprobante NO cancela el Diamante pendiente.
            # La intención guardada sobrevive a mensajes, reintentos y reinicios.
            wanted = set(existing) | set(desired)
        remaining = tuple(name for name in PRICES if name in wanted - excluded)
        await conn.execute("""UPDATE tickets SET rangos_solicitados=$2,
            estado=CASE WHEN cardinality($2::text[]) > 0 AND COALESCE(estado,'abierto') NOT IN ('pausado','salio','cerrado')
                THEN 'abierto' ELSE estado END WHERE channel_id=$1""",
            ticket_id, list(remaining) or None)
        return remaining

    async def remember(self, ticket_id, user_id, desired, *, owned=()):
        """Persiste el pedido antes de leer archivos o llamar a la IA."""
        async with self.pool.acquire(timeout=10) as conn:
            async with conn.transaction():
                await conn.execute("SELECT pg_advisory_xact_lock($1)", ticket_id)
                return await self._remember(conn, ticket_id, user_id, desired, owned=owned)

    async def set_requested(self, ticket_id, desired):
        """Reemplaza explícitamente los rangos solicitados por decisión administrativa."""
        normalized = [name for name in PRICES if name in set(desired or ())]
        async with self.pool.acquire(timeout=10) as conn:
            async with conn.transaction():
                await conn.execute("SELECT pg_advisory_xact_lock($1)", ticket_id)
                ticket = await conn.fetchrow(
                    "SELECT user_id, estado FROM tickets WHERE channel_id=$1 FOR UPDATE", ticket_id
                )
                if not ticket:
                    return None
                if ticket['estado'] in ('salio', 'cerrado'):
                    return {'closed': True}
                await conn.execute(
                    "UPDATE tickets SET rangos_solicitados=$2 WHERE channel_id=$1",
                    ticket_id, normalized or None,
                )
                return {'user_id': ticket['user_id'], 'estado': ticket['estado'], 'desired': tuple(normalized)}

    async def prepare(self, ticket_id, user_id, desired=(), *, owned=(), replace_if_unpaid=False):
        async with self.pool.acquire(timeout=10) as conn:
            async with conn.transaction():
                await conn.execute("SELECT pg_advisory_xact_lock($1)", ticket_id)
                if await conn.fetchval("SELECT estado IN ('salio','cerrado') FROM tickets WHERE channel_id=$1", ticket_id):
                    return {'closed': True}
                raw_desired = tuple(desired or ())
                owned_set = set(owned or ())
                owned_requested = tuple(r for r in PRICES if r in (set(raw_desired) & owned_set))
                desired = await self._remember(
                    conn, ticket_id, user_id, raw_desired, owned=owned_set, replace_if_unpaid=replace_if_unpaid
                )
                pending = await conn.fetchrow("""SELECT * FROM pagos WHERE ticket_id=$1 AND user_id=$2
                    AND entrega_estado IN ('preparado','reintentar','manual') ORDER BY pago_id LIMIT 1""", ticket_id, user_id)
                if pending:
                    if not recorded_payment(pending):
                        return {'blocked': True}
                    return {"delivery": dict(pending)}
                rows = await conn.fetch("""SELECT * FROM pagos WHERE ticket_id=$1 AND user_id=$2
                    AND entrega_estado='pendiente' ORDER BY pago_id FOR UPDATE""", ticket_id, user_id)
                eligible = [row for row in rows if current_payment(row["moneda"], row["metodo_pago"], legacy_bank=True)]
                if rows and not eligible:
                    return {'blocked': True}
                rows = eligible
                if not rows:
                    return {"empty": True}
                totals = {}
                for row in rows:
                    totals[row['moneda']] = totals.get(row['moneda'], Decimal(0)) + row['monto']
                # Nunca se suman pesos y cripto entre sí ni se utiliza saldo de medios retirados.
                split = split_purchase(totals, desired)
                for currency, amount in totals.items():
                    roles, missing = choose_roles(amount, currency, desired, owned=owned_set)
                    if not roles and currency in split:
                        roles = split[currency]
                    if not roles:
                        continue
                    expected_price = sum((PRICES[r][currency] for r in roles), Decimal(0))
                    overpaid = amount - expected_price
                    delivery_id = str(uuid4())
                    ids = [row['pago_id'] for row in rows if row['moneda'] == currency]
                    await conn.execute("""UPDATE pagos SET entrega_id=$2, roles_asignados=$3,
                        concepto=$4, entrega_estado='preparado', entrega_actualizada=CURRENT_TIMESTAMP, aviso_pendiente=FALSE
                        WHERE pago_id=ANY($1::int[])""", ids, delivery_id, list(roles), ", ".join(roles))
                    row = await conn.fetchrow("SELECT * FROM pagos WHERE entrega_id=$1 ORDER BY pago_id LIMIT 1", delivery_id)
                    return {
                        "delivery": dict(row),
                        "overpaid": overpaid,
                        "overpaid_currency": currency,
                        "expected_price": expected_price,
                        "paid_amount": amount,
                        "owned_overlap": owned_requested,
                    }
                currency = next(iter(totals))
                _, missing = choose_roles(totals[currency], currency, desired, owned=owned_set)
                pending_ids = [row['pago_id'] for row in rows]
                if len(totals) > 1:
                    return {"totals":totals,"missing":None,"desired":tuple(desired),"mixed":True,"pending_ids":pending_ids}
                already_owned = ()
                if not desired and owned_set:
                    if owned_requested:
                        already_owned = owned_requested
                    else:
                        inferred, _ = choose_roles(totals[currency], currency)
                        if inferred and set(inferred).issubset(owned_set):
                            already_owned = inferred
                if already_owned:
                    return {
                        "totals": totals,
                        "missing": None,
                        "desired": (),
                        "already_owned": already_owned,
                        "pending_ids": pending_ids,
                    }
                return {"totals": totals, "missing": missing, "desired": tuple(desired),"pending_ids":pending_ids}

    async def attempt(self, delivery_id):
        async with self.pool.acquire(timeout=10) as conn:
            return await conn.fetchval("""UPDATE pagos SET entrega_intentos=entrega_intentos+1,
                entrega_actualizada=CURRENT_TIMESTAMP WHERE entrega_id=$1
                AND entrega_estado IN ('preparado','reintentar') AND entrega_intentos < 3
                AND NOT EXISTS(SELECT 1 FROM tickets t WHERE t.channel_id=pagos.ticket_id AND t.estado IN ('pausado','salio','cerrado'))
                RETURNING entrega_intentos""", delivery_id)

    async def finish(self, delivery_id, ticket_id):
        async with self.pool.acquire(timeout=10) as conn:
            async with conn.transaction():
                await conn.execute("SELECT pg_advisory_xact_lock($1)", ticket_id)
                delivery = await conn.fetchrow("""SELECT roles_asignados FROM pagos
                    WHERE entrega_id=$1 AND ticket_id=$2 LIMIT 1""", delivery_id, ticket_id)
                if not delivery:
                    raise ValueError("Entrega sin comprobantes en este ticket")
                ticket = await conn.fetchrow("SELECT rangos_solicitados FROM tickets WHERE channel_id=$1 FOR UPDATE", ticket_id)
                assigned = set(delivery['roles_asignados'] or ())
                remaining = tuple(name for name in (ticket['rangos_solicitados'] or ()) if name not in assigned) if ticket else ()
                await conn.execute("""UPDATE pagos SET entrega_estado='entregado', entrega_actualizada=CURRENT_TIMESTAMP,
                    aviso_pendiente=TRUE WHERE entrega_id=$1 AND entrega_estado IN ('preparado','reintentar','manual')""", delivery_id)
                pending = await conn.fetchval("""SELECT EXISTS(SELECT 1 FROM pagos WHERE ticket_id=$1
                    AND entrega_estado IN ('pendiente','preparado','reintentar','manual'))""", ticket_id)
                await conn.execute("""UPDATE tickets SET estado=CASE WHEN estado IN ('pausado','salio','cerrado') THEN estado
                    WHEN $3 THEN 'abierto' ELSE 'completado' END, rangos_solicitados=$2,
                    ultimo_mensaje=CURRENT_TIMESTAMP WHERE channel_id=$1""",
                    ticket_id, list(remaining) or None, bool(remaining) or pending)
                return {'remaining': remaining, 'pending': pending}

    async def completed(self, ticket_id, user_id):
        async with self.pool.acquire(timeout=10) as conn:
            return await conn.fetch("""SELECT DISTINCT ON (entrega_id) * FROM pagos
                WHERE ticket_id=$1 AND user_id=$2 AND entrega_estado='entregado'
                AND entrega_id IS NOT NULL ORDER BY entrega_id,pago_id""", ticket_id, user_id)

    async def reopen(self, delivery_id, ticket_id, user_id):
        """Revisa acceso de una entrega registrada sin sumar otro pago ni inventar rangos."""
        async with self.pool.acquire(timeout=10) as conn:
            async with conn.transaction():
                await conn.execute("SELECT pg_advisory_xact_lock($1)", ticket_id)
                rows = await conn.fetch("""UPDATE pagos SET entrega_estado='preparado',
                    entrega_intentos=0, entrega_actualizada=CURRENT_TIMESTAMP
                    WHERE entrega_id=$1 AND ticket_id=$2 AND user_id=$3 AND entrega_estado='entregado'
                    AND NOT EXISTS(SELECT 1 FROM tickets t WHERE t.channel_id=pagos.ticket_id AND t.estado IN ('salio','cerrado'))
                    RETURNING *""", delivery_id, ticket_id, user_id)
                return dict(rows[0]) if rows else None

    async def failed(self, delivery_id, attempts):
        async with self.pool.acquire(timeout=10) as conn:
            await conn.execute("""UPDATE pagos SET entrega_estado=$2, entrega_actualizada=CURRENT_TIMESTAMP,
                aviso_pendiente=($2='manual')
                WHERE entrega_id=$1 AND entrega_estado IN ('preparado','reintentar')""",
                               delivery_id, 'manual' if attempts >= 3 else 'reintentar')

    async def paused(self, ticket_id):
        async with self.pool.acquire(timeout=10) as conn:
            return await conn.fetchval("SELECT estado IN ('pausado','salio','cerrado') FROM tickets WHERE channel_id=$1", ticket_id)

    async def notice(self, delivery_id):
        async with self.pool.acquire(timeout=10) as conn:
            return await conn.fetchrow("""SELECT * FROM pagos WHERE entrega_id=$1
                AND entrega_estado IN ('entregado','manual') AND aviso_pendiente ORDER BY pago_id LIMIT 1""", delivery_id)

    async def notified(self, delivery_id):
        async with self.pool.acquire(timeout=10) as conn:
            await conn.execute("UPDATE pagos SET aviso_pendiente=FALSE WHERE entrega_id=$1 AND entrega_estado IN ('entregado','manual')", delivery_id)

    async def pending_notified(self, ticket_id, user_id, payment_ids):
        async with self.pool.acquire(timeout=10) as conn:
            await conn.execute("""UPDATE pagos SET aviso_pendiente=FALSE
                WHERE ticket_id=$1 AND user_id=$2 AND entrega_estado='pendiente'
                AND pago_id=ANY($3::int[])""", ticket_id, user_id, list(payment_ids))

    async def pending_purchases(self):
        async with self.pool.acquire(timeout=10) as conn:
            return await conn.fetch("""SELECT DISTINCT p.ticket_id,p.user_id,p.guild_id FROM pagos p
                JOIN tickets t ON t.channel_id=p.ticket_id
                WHERE p.entrega_estado='pendiente' AND p.aviso_pendiente
                AND COALESCE(p.entrega_actualizada,p.fecha_pago) < CURRENT_TIMESTAMP - INTERVAL '2 minutes'
                AND t.estado IS DISTINCT FROM 'pausado'
                AND t.estado IS DISTINCT FROM 'salio' AND t.estado IS DISTINCT FROM 'cerrado'
                AND ((p.moneda='ARS' AND (p.metodo_pago IS NULL OR p.metodo_pago IN ('transferencia','mercadopago','uala','otro')))
                    OR (p.moneda='USDT' AND p.metodo_pago='binance'))
                ORDER BY p.ticket_id,p.user_id,p.guild_id LIMIT 25""")

    async def recoverable(self):
        async with self.pool.acquire(timeout=10) as conn:
            return await conn.fetch("""SELECT DISTINCT ON (p.entrega_id) p.* FROM pagos p
                JOIN tickets t ON t.channel_id=p.ticket_id
                WHERE ((p.entrega_estado IN ('preparado','reintentar','manual')
                    AND COALESCE(p.entrega_actualizada,p.fecha_pago) < CURRENT_TIMESTAMP - INTERVAL '2 minutes')
                    OR (p.entrega_estado IN ('entregado','manual') AND p.aviso_pendiente))
                AND ((p.moneda='ARS' AND (p.metodo_pago IS NULL OR p.metodo_pago IN ('transferencia','mercadopago','uala','otro')))
                    OR (p.moneda='USDT' AND p.metodo_pago='binance')
                    OR (p.moneda='USD' AND p.metodo_pago='paypal' AND p.politica_precio=$1))
                AND t.estado IS DISTINCT FROM 'pausado'
                AND t.estado IS DISTINCT FROM 'salio' AND t.estado IS DISTINCT FROM 'cerrado'
                ORDER BY p.entrega_id, p.pago_id LIMIT 25""", CAMPAIGN_ID)
