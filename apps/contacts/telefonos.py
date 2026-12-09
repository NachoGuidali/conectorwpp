"""Validación de teléfonos antes de guardarlos o iniciar una conversación."""
import re

from .importar import _quitar_15


def limpiar_telefono(telefono: str) -> str:
    """Deja solo '+' y dígitos: '+54 9 11 3355-8877' → '+5491133558877'."""
    digitos = re.sub(r'\D', '', telefono or '')
    if (telefono or '').strip().startswith('00'):
        digitos = digitos[2:]
    return '+' + digitos if digitos else ''


def sugerir_telefono(telefono: str) -> str:
    """Número corregido cuando se puede deducir sin adivinar (sobra el 15 de celular), o ''."""
    d = limpiar_telefono(telefono)[1:]
    if not d.startswith('54'):
        return ''
    nacional = d[3:] if d.startswith('549') else d[2:]
    sin_15 = _quitar_15(nacional)
    if sin_15 != nacional and re.fullmatch(r'(11|2\d|3\d)\d{8}', sin_15):
        return '+549' + sin_15
    return ''


def error_telefono(telefono: str) -> str:
    """
    Motivo por el que el número no puede ser válido, o '' si parece correcto.
    Argentina: código de área + número son 10 dígitos y el área empieza con 11, 2 o 3.
    """
    crudo = (telefono or '').strip()
    con_codigo = crudo.startswith(('+', '00'))
    numero = limpiar_telefono(crudo)
    d = numero[1:]
    if not d:
        return 'El teléfono no tiene números.'

    if d.startswith('54'):
        nacional = d[3:] if d.startswith('549') else d[2:]
        sugerido = sugerir_telefono(numero)
        if sugerido:
            return f'Al número {numero} le sobra el 15. Debería ser {sugerido}.'
        if nacional.startswith('15'):
            return (f'Al número {numero} le falta el código de área: tiene el 15 en su lugar. '
                    'Va +549 + código de área + número, sin el 15 (ej: +5491122334455).')
        if len(nacional) != 10:
            return (f'El número {numero} tiene dígitos de {"menos" if len(nacional) < 10 else "más"}. '
                    'Va +549 + código de área + número (ej: +5491122334455).')
        if not re.match(r'11|2|3', nacional):
            return f'El código de área de {numero} no existe en Argentina. Revisá el número.'
        return ''

    if not con_codigo and len(d) <= 10 or d.startswith('0'):
        return (f'Al número {crudo} le falta el código de país. '
                'Para Argentina va +549 + código de área + número, sin 0 ni 15 (ej: +5491122334455).')
    if not 8 <= len(d) <= 15 or (d.startswith('1') and not re.fullmatch(r'1[2-9]\d{9}', d)):
        return f'El número {numero} no es válido. Revisá el código de país y la cantidad de dígitos.'
    return ''
