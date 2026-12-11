"""Respuestas locales, contexto verificable y envío acotado a Discord."""

import asyncio
import re

import discord

from receipts import normalize, requested_roles
from payment_policy import (BANK_HOLDER, bank_holder_query, payment_context,
                            safe_payment_response, obsolete_payment_reference, payment_copy)


PAYMENT_QUERY = r'\b(alias|cbu|cvu|titular|datos de pago|como (pago|pagar)|binance|usdt|usd|dolares|metodos? de pago|tarjeta|cripto|\w*pay\w*)\b'


def local_answer(content, *, suggestion=False, purchase=None):
    methods, details, prices, suggestion_prices = payment_copy()
    text = re.sub(r'<@!?\d+>', '', normalize(content)).strip(' ¡!¿?.\n')
    if bank_holder_query(content):
        return f'El titular de la cuenta para transferencias en pesos es **{BANK_HOLDER}**.'
    if suggestion:
        if obsolete_payment_reference(content) or re.search(PAYMENT_QUERY, text) or re.search(r'\b(pagar|pago|precios?|cuanto|cuesta|cuestan|valor)\b', text):
            return (f"La petición cuesta **{suggestion_prices}**. Primero mandá la plataforma de contenido "
                    "y su red social; esperá la confirmación de disponibilidad de administración antes de pagar. " + methods)
        if re.fullmatch(r'(hola|buenas|buen dia|buenas tardes|buenas noches)( bot)?', text):
            return "¡Hola! Mandame la plataforma de contenido y la red social de la modelo que querés pedir. Administración revisará si está disponible."
        return None
    desired = requested_roles(content)
    purchase = purchase or {}
    owned = set(purchase.get('owned_roles') or ())
    effective_desired = tuple(role for role in desired if role not in owned)
    followup = effective_desired and (purchase.get('has_attachment') or purchase.get('receipt_reading') or
                                      purchase.get('state') in ('delivered','receipt_pending','delivery_pending'))
    if purchase.get('has_attachment') or purchase.get('receipt_reading') or purchase.get('state') in ('receipt_pending','delivery_pending'):
        followup = followup or text in ('','y','ya','listo','hola','buenas','ok') or re.search(
            r'\b(que paso|cuando|me faltan?|sigo esperando|estafa|reclamo|nadie responde|y ahora)\b', text)
    if followup or re.search(r'\b(ya pague|ya transferi|ya mande|ya envie|mande la foto|pase la foto|comprobante|mi rango|mi rol|mis rangos|no me (llego|llegaron|dieron|da|dan)|donde (esta|estan))\b', text):
        reading = purchase.get('receipt_reading')
        shown_roles = purchase.get('pending_roles') or effective_desired
        prefix = f"El pedido es **{', '.join(shown_roles)}**. " if effective_desired and shown_roles else ''
        if reading == 'pending':
            return prefix + "Tu comprobante está en el ticket y su lectura sigue pendiente. El bot reintentará automáticamente; no hace falta reenviarlo ni volver a pagar."
        if reading == 'manual':
            if purchase.get('state') == 'delivered':
                return ("Los rangos registrados figuran entregados. Hay un comprobante que sigue para revisión "
                        "de administración; si te falta un rango, decime cuál. No vuelvas a pagar.")
            return prefix + "La lectura del comprobante quedó para revisión de administración. El ticket se conserva; no vuelvas a pagar."
        state = (purchase or {}).get('state')
        if state == 'delivered':
            return "Los rangos registrados para esta compra ya fueron entregados. Si no podés ver algún canal, decime cuál para revisar el acceso."
        if state == 'delivery_pending':
            return "Tu comprobante está registrado y la entrega de rangos sigue pendiente. Administración ya tiene el caso para revisar; no vuelvas a pagar."
        if state == 'receipt_pending':
            if (purchase or {}).get('pending_roles'):
                return (f"El pedido sigue abierto para **{', '.join(purchase['pending_roles'])}**. "
                        "Los comprobantes que recibí quedan registrados. Si ya mandaste todo, administración tiene que revisar el pedido completo; no vuelvas a pagar.")
            return "Tu comprobante quedó registrado. Decime qué rangos querés para comprobar el saldo y completar la entrega; no vuelvas a pagar."
        if (purchase or {}).get('has_attachment'):
            return "Veo que ya mandaste un archivo, pero todavía no tengo una validación confirmada. Voy a pedir que revisen el caso; no vuelvas a pagar."
        return "Para revisar tu compra necesito la foto o PDF del comprobante acá y qué rangos querés. El bot no está conectado al banco; no hace falta pagar otra vez."
    if obsolete_payment_reference(content) or re.search(PAYMENT_QUERY, text):
        if re.search(r'\b(precio|precios|cuanto|cuestan|cuesta|valor|valen)\b', text):
            return prices + '\n\n' + details
        return methods + '\n\n' + details + "\nDespués mandá el comprobante y los rangos que elegiste."
    if re.search(r'\b(precio|precios|cuanto|cuestan|cuesta|valor|valen)\b', text):
        return prices
    if re.search(r'\b(incluye|incluyen|diferencia|diferencias|desbloquea|desbloquean)\b', text):
        return ("Cada rango da acceso a su propio catálogo. **Diamante no incluye Oro ni Plata**; para ver todo necesitás los tres. "
                "Oro y Diamante habilitan los canales extra; Plata no.\n" + prices)
    if re.search(r'\b(dura|duran|duracion|vence|vencen|renovar|mensual|permanente|permanentes)\b', text):
        return "Los rangos son **permanentes**, sin renovación mensual. Cada uno habilita únicamente su propio contenido."
    if re.search(r'\b(no (encuentro|veo)|no puedo ver|no aparece|no me aparece)\b', text):
        if (purchase or {}).get('state') == 'delivered':
            return ("La entrega de tu compra figura completada. Oro y Diamante habilitan los canales extra, incluida Comunidad. "
                    "Si un canal no aparece, administración tiene que revisar sus permisos; no compres el rango otra vez.")
        return "Decime qué rango tenés y qué canal no aparece, así podemos revisar el acceso. Cada rango habilita su propio contenido."
    if re.fullmatch(r'(hola|buenas|buen dia|buenas tardes|buenas noches)( bot)?', text):
        return "¡Hola! ¿Querés conocer los rangos o necesitás ayuda con una compra? Si ya pagaste, mandá el comprobante y los rangos que elegiste."
    if re.fullmatch(r'(muchas )?gracias( bot)?|dale gracias|perfecto gracias', text):
        return "¡De nada! Si necesitás algo más con tu acceso, decime."
    if re.search(r'\b(entrega|demora|tarda)\b', text):
        return "La entrega es automática cuando el comprobante y los rangos quedan confirmados. Si hay una demora técnica, se conserva el ticket y administración puede ayudarte."
    if re.fullmatch(r'adios( bot)?|chau|hasta luego', text):
        return "¡Hasta luego! Si necesitás algo más, escribí por acá."
    return None


def message_chunks(text, limit=1900, *, query=''):
    text = re.sub(r'@(everyone|here)\b','',str(text),flags=re.I)
    text = safe_payment_response(re.sub(r'\[GRANT_ROLE:[^\]]*\]', '', str(text)).strip(),
                                 allow_bank_holder=bank_holder_query(query))
    if not text:
        text = 'Decime qué necesitás revisar y te ayudo.'
    chunks = []
    while text:
        end = min(len(text), limit)
        if end < len(text):
            split = max(text.rfind('\n', 0, end), text.rfind(' ', 0, end))
            if split > limit // 2:
                end = split
        chunks.append(text[:end])
        text = text[end:].lstrip()
    return chunks


async def send_response(message, text):
    """Si falla el envío, propaga el error para que la bandeja lo reintente."""
    result = None
    for chunk in message_chunks(text, query=getattr(message, 'content', '')):
        for attempt in range(3):
            try:
                result = await message.reply(chunk, allowed_mentions=discord.AllowedMentions.none(),
                                             mention_author=False)
                break
            except discord.HTTPException as exc:
                if exc.status not in (429, 500, 502, 503, 504) or attempt == 2:
                    raise
                await asyncio.sleep(min(float(getattr(exc, 'retry_after', 1) or 1), 5))
    return result


def author_label(message, owner_id):
    if message.author.bot:
        return 'BOT'
    permissions = getattr(message.author, 'guild_permissions', None)
    if message.author.id == owner_id or getattr(permissions, 'administrator', False):
        return 'ADMINISTRACION'
    return 'CLIENTE'


def history_line(message, owner_id):
    attachment_note = ' [adjuntó archivo]' if message.attachments else ''
    return f"{author_label(message, owner_id)}: {payment_context(message.content[:1600])}{attachment_note}"
