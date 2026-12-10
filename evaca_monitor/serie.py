"""Cálculo puro de la serie tipo fondo con índice base 100.

Funciones sin acceso a disco ni a red: reciben la respuesta ya descargada y
devuelven las filas ordenadas. Así son fáciles de probar.

Hay dos fuentes:

* la rentabilidad **mensual** del perfil: es el cierre de cada mes cerrado y
  manda sobre el chart;
* el **chart diario** público de los dos últimos años: da los días. Los meses
  cerrados que caben en el chart se calibran para que su producto acabe
  exactamente en la rentabilidad mensual; el mes en curso se publica tal cual,
  solo con sus días de chart (sus stats son MTD y no se usan). Un mes cuyo
  chart ya coincide con la rentabilidad mensual no se calibra: sus días quedan
  como datos de chart (`D`), igual que los del mes en curso.

El JSON guarda los datos reales: la base, el cierre exacto de cada mes, los
días de chart calibrados o sin adaptar y los meses antiguos que solo tienen
rentabilidad mensual. Encima, para el HTML, `daily_rows` rellena los huecos de
los meses que no tienen días de chart.

El relleno de los meses que no tienen chart (`A`) se calcula al vuelo,
interpolando entre el cierre del mes anterior y el de este: la serie no copia
el cierre de fin de mes en el día 1 del mes siguiente. Portfolio Performance
empieza a dibujar cada serie en su primera cotización del periodo, y la rejilla
diaria ya le da un punto en cada día de los meses cerrados.

Si una lectura de stats cambia el cierre de un mes que el chart ya no cubre
(ventana de dos años), los días guardados de ese mes se recalibran con su misma
forma hasta el cierre nuevo: el mes no se queda con los días de un cierre
viejo.

Ningún dato de este módulo lleva el nombre completo del trader: todo lo que se
publica se nombra con `serie_id(usuario)`, un identificador estable que acaba
en una pista de 2 caracteres del usuario.
"""

from __future__ import annotations

import calendar
import hashlib
import logging
import math
import unicodedata
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

log = logging.getLogger(__name__)

# Tipos de fila admitidos en el histórico.
KIND_BASE = "base"
KIND_MONTH = "month"
# Día de chart sin calibrar: el mes en curso o un mes cerrado que aún no se ha
# adaptado (chart y stats ya coinciden, factor 1).
KIND_DAY = "day"
# Ancla del día 1 de un mes: ya no se genera (el relleno `A` interpola entre
# los cierres de mes) y solo se conserva para leer ficheros antiguos. Una pasada
# nueva no guarda ninguna.
KIND_ANCHOR = "anchor"
# Día de un mes cerrado realmente calibrado con el cierre mensual: el factor
# aplicado no es 1. Se marca aparte de `day` para que un fallo del chart no lo
# confunda con una muestra sin adaptar y para que `daily_rows` sepa que ese mes
# ya tiene rejilla propia.
KIND_CALIBRATED = "c"
KINDS = (KIND_BASE, KIND_MONTH, KIND_DAY, KIND_ANCHOR, KIND_CALIBRATED)

# Tipo transitorio: punto diario interpolado de un mes ya cerrado. Solo existe
# mientras se prepara el HTML; nunca se guarda en el histórico (por eso no está
# en KINDS y PriceRow.from_dict lo rechaza).
KIND_FILL = "fill"

# Cien: valor inicial del índice.
BASE_VALUE = 100.0

# Diferencia mínima entre el cierre guardado de un mes y el que sale de los
# stats nuevos para recalibrar sus días. Por debajo de la última cifra que se
# guarda (4 decimales) el cambio no se nota en la serie.
TOLERANCIA_CIERRE = 1e-4

# Diferencia máxima (en puntos porcentuales) entre el chart y stats para no
# calibrar un mes: se considera que el chart ya termina en el cierre de stats
# (los stats vienen con dos decimales), sus días se publican como `D` y no se
# tocan. Por encima de 0,1 pp hay que adaptarlos y se publican como `C`.
TOLERANCIA_SIN_CALIBRAR = 0.1

# Prefijo del hash. No es decorativo: separa estos ids de cualquier otro hash
# que se pudiera calcular con el mismo nombre de usuario.
PREFIJO_ID = "evaca:"

# Forma del id publicado: `0f1e2d3c4-ab`, siempre 12 caracteres.
#   9 hex del sha256 + "-" + 2 caracteres del usuario (minúsculas, ASCII).
# Los 9 hex son aleatorios y no se pueden leer al revés; la pista solo sirve
# para reconocer la serie de un vistazo. Cambiar estas cifras cambia TODAS las
# URLs del feed y obliga a migrar los ficheros: no se tocan a la ligera.
HEX_ID = 9
PISTA_ID = 2
# Longitud del id anterior (12 hex), solo para migrar ficheros ya publicados.
HEX_ID_HEREDADO = 12

# Periodos que admite el chart público.
CHART_PERIODS = frozenset(
    {
        "currMonth",
        "oneMonthAgo",
        "twoMonthsAgo",
        "currQuarter",
        "threeMonthsAgo",
        "sixMonthsAgo",
        "currYear",
        "oneYearAgo",
        "lastYear",
        "lastTwoYears",
    }
)
CHART_WINDOW = "lastTwoYears"


class SeriesError(Exception):
    """El histórico o el chart no permiten construir una serie válida."""


@dataclass(frozen=True, slots=True)
class MonthGain:
    """Rentabilidad de un mes según la respuesta del endpoint.

    `start` es el día de inicio del mes (el primero, salvo el mes de alta) y
    `gain` la rentabilidad de ese mes en porcentaje. Es el cambio de equity del
    mes natural con ingresos y retiros compensados, así que vale como cierre
    mensual. El `yearly` de la respuesta no se usa: es el compuesto de estos
    mensuales, no una fuente independiente.
    """

    start: date
    gain: float
    is_simulation: bool = False


@dataclass(frozen=True, slots=True)
class ChartPoint:
    """Un punto del chart diario: fecha y nivel de la cartera simulada."""

    date: date
    equity: float


@dataclass(frozen=True, slots=True)
class PriceRow:
    """Una fila del histórico: fecha, índice de cierre y tipo de fila.

    `gain` es la rentabilidad original (%) que originó la fila. Solo se usa
    para el HTML (atributo `rentab`) y no se guarda en JSON: las filas que
    vienen de un archivo antiguo lo reconstruyen a partir del cierre.
    """

    date: date
    close: float
    kind: str
    gain: float | None = field(default=None, compare=False, repr=False)

    def to_dict(self) -> dict[str, Any]:
        """Convierte la fila al formato que se guarda en JSON."""
        return {
            "date": self.date.isoformat(),
            "close": round(self.close, 4),
            "kind": self.kind,
        }

    @classmethod
    def from_dict(cls, raw: Any) -> PriceRow | None:
        """Crea una fila desde JSON; devuelve None si el dato está roto."""
        if not isinstance(raw, dict):
            return None
        try:
            fecha = date.fromisoformat(str(raw["date"]))
            cierre = float(raw["close"])
            tipo = str(raw["kind"])
        except (KeyError, TypeError, ValueError):
            return None
        if tipo not in KINDS or not math.isfinite(cierre) or not cierre > 0:
            return None
        return cls(date=fecha, close=round(cierre, 4), kind=tipo)


@dataclass(slots=True)
class SeriesBuild:
    """Resultado de construir una serie: filas y auditoría de los meses."""

    rows: list[PriceRow]
    months: dict[str, dict[str, Any]]


def _hash_usuario(usuario: str) -> str:
    """sha256 del usuario normalizado, en hexadecimal completo."""
    limpio = usuario.strip().lower()
    return hashlib.sha256(f"{PREFIJO_ID}{limpio}".encode("utf-8")).hexdigest()


def pista_id(usuario: str) -> str:
    """Los 2 caracteres del usuario que lleva el id, con relleno a la izquierda.

    Minúsculas y solo ASCII `a-z0-9`: los acentos se quitan (`á` pasa a `a`) y
    lo que no sea letra o número se descarta (`ana.b` pasa a `an`). Si después
    de filtrar quedan menos de 2 se rellenan con `-` por delante (`a` pasa a
    `-a` y un nombre sin letras ni números pasa a `--`).
    """
    texto = unicodedata.normalize("NFKD", usuario.strip().lower())
    letras = [
        caracter for caracter in texto if caracter.isascii() and caracter.isalnum()
    ]
    return "".join(letras[:PISTA_ID]).rjust(PISTA_ID, "-")


def serie_id(usuario: str) -> str:
    """Identificador estable de un trader: 9 hex + "-" + 2 caracteres.

    `serie_id(u) = sha256("evaca:" + u.strip().lower())[:9] + "-" + pista(u)`.

    Todo lo que se publica (`data/series/<id>.json`, `data/prices/<id>` y el
    resumen de `data/state.json`) se nombra con este id: el nombre completo del
    trader solo existe en la lista privada y en el mapa privado (`Mapas.md`), y
    el id lleva una pista de 2 caracteres, nunca el nombre entero.

    Es determinista a propósito: el mismo usuario da siempre el mismo id, así
    que su serie no se pierde entre pasadas. Los 9 hex no dicen de quién es: la
    pista solo insinúa las 2 primeras letras del usuario.
    """
    return f"{_hash_usuario(usuario)[:HEX_ID]}-{pista_id(usuario)}"


def serie_id_heredado(usuario: str) -> str:
    """Id de antes (`sha256(...)[:12]`): solo para migrar ficheros publicados.

    Los ids anteriores no se pueden recalcular de otra forma, así que esta
    fórmula se conserva para localizar la serie de un trader la primera vez
    que se ejecuta esta versión.
    """
    return _hash_usuario(usuario)[:HEX_ID_HEREDADO]


def parse_monthly(payload: Any) -> list[MonthGain]:
    """Extrae los meses de la respuesta del endpoint.

    Descarta las entradas incompletas en lugar de fallar: una respuesta con
    un mes roto sigue sirviendo para el resto.
    """
    if not isinstance(payload, dict):
        raise SeriesError("la respuesta del endpoint no es un objeto JSON")
    monthly = payload.get("monthly")
    if not isinstance(monthly, list):
        raise SeriesError("la respuesta del endpoint no trae la lista 'monthly'")

    puntos: list[MonthGain] = []
    for entrada in monthly:
        if not isinstance(entrada, dict):
            continue
        inicio = _parse_start(entrada.get("start"))
        ganancia = _parse_gain(entrada.get("gain"))
        if inicio is None or ganancia is None:
            continue
        puntos.append(
            MonthGain(
                start=inicio,
                gain=ganancia,
                is_simulation=bool(entrada.get("isSimulation")),
            )
        )
    return puntos


def clean_monthly(monthly: Sequence[MonthGain]) -> list[MonthGain]:
    """Filtra simulaciones, ordena, quita duplicados y el mes parcial.

    Devuelve solo meses completos, del más antiguo al más reciente.
    """
    puntos = [punto for punto in monthly if not punto.is_simulation]
    puntos.sort(key=lambda punto: punto.start)

    # Un solo punto por mes: si hay varios, gana el de fecha de inicio mayor.
    por_mes: dict[tuple[int, int], MonthGain] = {}
    for punto in puntos:
        por_mes[(punto.start.year, punto.start.month)] = punto
    puntos = [por_mes[clave] for clave in sorted(por_mes)]

    # El primer mes puede ser el mes de alta: si no empieza el día 1, se tira.
    if puntos and puntos[0].start.day != 1:
        puntos = puntos[1:]

    if not puntos:
        raise SeriesError("la respuesta no tiene ningún mes completo")
    return puntos


# ---------------------------------------------------------------------- #
# Chart diario
# ---------------------------------------------------------------------- #
def parse_chart(payload: Any, window: str = CHART_WINDOW) -> list[ChartPoint]:
    """Extrae los puntos diarios de la respuesta del chart.

    La respuesta trae la ventana pedida dentro de `simulation`. Se rechaza el
    chart entero si falta la estructura, si no hay ningún punto, si una fecha
    no crece, si se repite o si un nivel no es positivo: publicar medio chart
    sería peor que no publicar ninguno.
    """
    if window not in CHART_PERIODS:
        raise SeriesError(f"periodo de chart no válido: {window!r}")
    if not isinstance(payload, dict):
        raise SeriesError("la respuesta del chart no es un objeto JSON")
    simulacion = payload.get("simulation")
    if not isinstance(simulacion, dict):
        raise SeriesError("la respuesta del chart no trae 'simulation'")
    ventana = simulacion.get(window)
    if not isinstance(ventana, dict):
        raise SeriesError(f"la respuesta del chart no trae la ventana {window!r}")
    chart = ventana.get("chart")
    if not isinstance(chart, list):
        raise SeriesError("la ventana del chart no trae la lista 'chart'")

    pares: list[tuple[str, float]] = []
    for entrada in chart:
        if not isinstance(entrada, dict):
            raise SeriesError("hay un punto del chart que no es un objeto")
        fecha = _parse_timestamp(entrada.get("timestamp"))
        equity = _parse_equity(entrada.get("equity"))
        if fecha is None or equity is None:
            raise SeriesError("hay un punto del chart incompleto")
        pares.append((fecha, equity))
    if not pares:
        raise SeriesError("el chart no tiene ningún punto")
    return _validar_puntos(pares)


def parse_chart_points(raw: Any) -> list[ChartPoint]:
    """Valida los puntos guardados en JSON: [["2024-01-01", 10009.0], ...]."""
    if not isinstance(raw, list):
        raise SeriesError("los puntos del chart guardado no son una lista")
    pares: list[tuple[str, float]] = []
    for entrada in raw:
        if not isinstance(entrada, (list, tuple)) or len(entrada) < 2:
            raise SeriesError("hay un punto guardado del chart incompleto")
        fecha = _parse_start(entrada[0])
        equity = _parse_equity(entrada[1])
        if fecha is None or equity is None:
            raise SeriesError("hay un punto guardado del chart incompleto")
        pares.append((fecha.isoformat(), equity))
    if not pares:
        raise SeriesError("el chart guardado no tiene ningún punto")
    return _validar_puntos(pares)


def monthly_returns(points: Sequence[ChartPoint]) -> dict[tuple[int, int], float]:
    """Retorno de cada mes del chart por cierre-contra-cierre.

    El retorno de un mes es `P(último día del mes) / P(último día del mes
    anterior) - 1`. El primer mes del chart no aparece: no hay cierre del mes
    anterior dentro de la ventana y el nivel inicial no se usa.
    """
    ultimo: dict[tuple[int, int], float] = {}
    for punto in points:
        ultimo[(punto.date.year, punto.date.month)] = punto.equity
    claves = sorted(ultimo)
    retornos: dict[tuple[int, int], float] = {}
    for anterior, actual in zip(claves, claves[1:], strict=False):
        if _next_month(anterior) != actual:
            continue
        base = ultimo[anterior]
        if base <= 0:
            continue
        retornos[actual] = (ultimo[actual] / base - 1) * 100
    return retornos


# ---------------------------------------------------------------------- #
# Construcción de la serie
# ---------------------------------------------------------------------- #
def build_series(
    monthly: Sequence[MonthGain],
    today: date,
    history: Iterable[PriceRow] = (),
    chart: Iterable[ChartPoint] | None = None,
    *,
    checked_at: str = "",
) -> list[PriceRow]:
    """Construye la serie completa, ordenada y sin fechas duplicadas.

    Es el envoltorio de `build_series_full` para quien solo necesita las
    filas (los tests y cualquier uso futuro).
    """
    return build_series_full(
        monthly,
        today,
        history=history,
        chart=chart,
        checked_at=checked_at,
    ).rows


def build_series_full(
    monthly: Sequence[MonthGain],
    today: date,
    history: Iterable[PriceRow] = (),
    chart: Iterable[ChartPoint] | None = None,
    *,
    checked_at: str = "",
    prev_months: Mapping[str, Any] | None = None,
) -> SeriesBuild:
    """Construye las filas y la auditoría de los meses calibrados.

    monthly: meses de la respuesta (se limpian aquí dentro).
    today: fecha de hoy en Europe/Madrid.
    history: filas ya guardadas; se conservan los días de chart reales (`C` y
    `D`) de los meses que no se reconstruyen en esta pasada.
    chart: puntos diarios del chart público, o None si no hay chart disponible.
    prev_months: auditoría guardada por mes; al recalibrar un mes sin chart se
    conservan de ella los datos que no se pueden deducir de los días (`complete`
    y la desviación real del chart).

    El mes en curso no se usa como cierre: solo se publican sus días de chart
    (`D`), sin calibrar. El `gain` de ese mes en la respuesta es MTD y no vale.
    Mientras stats no trae el cierre del mes anterior (del día 1 al 5), ese
    cierre se **estima** con los retornos del chart y se publican sus días que
    falten (`D`) para que no haya huecos; cuando llega el cierre exacto, el mes
    se recalibra como un mes cerrado.

    Reglas de los meses cerrados con chart:

    * el cierre `M` es siempre el `gain` exacto de la rentabilidad mensual;
    * si el chart tiene cotización en los dos cierres del mes (el del mes
      anterior, que es el `M` ya en la serie, y el de este) y su rentabilidad
      ya coincide con stats (hasta 0,1 pp), no se calibra: los días se publican
      como `D` (dato de chart sin adaptar);
    * en cualquier otro caso manda stats: los días con movimiento se
      multiplican por un factor constante para que el producto del mes acabe
      en su cierre, también si al chart le falta uno de los dos cierres o va
      en sentido contrario. Esos días se publican como `C`;
    * los días con retorno 0 se quedan en 0;
    * solo se marca `rejected` si no hay forma matemática de repartir el
      cierre (ningún día con movimiento y un mes que no es plano, o un factor
      inválido). En ese caso se publica `M` + relleno `A`.

    Regla de los meses cerrados sin chart (fuera de la ventana del chart, o con
    el chart caído):

    * si el mes ya tenía días reales guardados y su cierre guardado no coincide
      con el de stats, se recalibran esos días con un factor constante (misma
      regla que con el chart) hasta el cierre nuevo; si coinciden, se conservan
      tal cual. Un mes sin días guardados se publica `M` + relleno `A`.

    El umbral de aviso (`alert_pp`) no cambia el cálculo: el aviso por
    Telegram lo decide `serie_run` a partir de la auditoría que devuelve esta
    función. `cap_pp` tampoco impide calibrar: en `serie_run` solo marca el
    chart como poco fiable para el aviso y la recomendación.
    """
    meses = clean_monthly(monthly)
    clave_actual = (today.year, today.month)
    stats = {(mes.start.year, mes.start.month): mes.gain for mes in meses}
    historial = list(history)

    # Días y cierre guardados de cada mes: permiten recalibrar un mes que el
    # chart ya no trae en vez de dejar sus días anclados a un cierre viejo.
    guardadas: dict[tuple[int, int], list[PriceRow]] = {}
    cierres: dict[tuple[int, int], float] = {}
    for fila in sorted(historial, key=lambda fila: fila.date):
        clave_fila = (fila.date.year, fila.date.month)
        if fila.kind in (KIND_CALIBRATED, KIND_DAY):
            guardadas.setdefault(clave_fila, []).append(fila)
        elif fila.kind == KIND_MONTH:
            cierres[clave_fila] = fila.close
    guardadas_por_fecha = {fila.date: fila for fila in historial}

    puntos_chart = [
        punto for punto in _normalizar_chart(chart) if punto.date <= today
    ]
    por_mes, ultimo_mes = _chart_by_month(puntos_chart)
    # Nivel del chart en cada fecha: sirve para exigir cotización en los dos
    # cierres del mes (el del anterior y el de este) antes de compararlo.
    niveles = {punto.date: punto.equity for punto in puntos_chart}

    filas: dict[date, PriceRow] = {}

    # Fila base: un día antes del primer mes completo, con valor 100.
    fecha_base = meses[0].start - timedelta(days=1)
    filas[fecha_base] = PriceRow(date=fecha_base, close=BASE_VALUE, kind=KIND_BASE)
    cierre_previo = BASE_VALUE

    # Nivel del chart que corresponde al cierre de la serie al empezar el mes.
    # Normalmente es el último punto del chart del mes anterior; si un mes
    # queda intermedio, se sustituye por un nivel sintético en el cierre de
    # stats para que el mes siguiente se mida desde el `M`.
    primera = (meses[0].start.year, meses[0].start.month)
    base_chart = ultimo_mes.get(_prev_month(primera))

    # Un mes con cierre `M` guardado que ya no viene en stats (respuesta
    # incompleta o mes retirado) no puede desaparecer de la cadena: si se
    # omite, todos los cierres posteriores se recalculan con otro punto de
    # partida. Se conserva su cierre guardado y se sigue desde ahí.
    por_clave = {(mes.start.year, mes.start.month): mes for mes in meses}
    ausentes = {
        clave: cierre
        for clave, cierre in cierres.items()
        if clave not in por_clave and primera <= clave < clave_actual
    }

    # Meses cuyos días de chart se han decidido en esta pasada. Los que no
    # estén aquí conservan sus `C`/`D` guardados: si el chart falla o una
    # ventana antigua ya no lo cubre, lo publicado no se borra.
    decididos: set[tuple[int, int]] = set()
    auditoria: dict[str, dict[str, Any]] = {}

    for clave in sorted(set(por_clave) | set(ausentes)):
        if clave >= clave_actual:
            continue

        mes = por_clave.get(clave)
        if mes is None:
            # Sin stats no hay cierre nuevo que aplicar: se conserva el `M`
            # guardado para que la serie no se descuadre en silencio.
            cierre_mes = round(ausentes[clave], 4)
            ganancia_guardada = _gain_from_close(cierre_mes, cierre_previo)
            ultimo_dia = _last_day(date(clave[0], clave[1], 1))
            filas[ultimo_dia] = PriceRow(
                date=ultimo_dia,
                close=cierre_mes,
                kind=KIND_MONTH,
                gain=ganancia_guardada if ganancia_guardada is not None else 0.0,
            )
            log.warning(
                "%04d-%02d: el mes no viene en stats; se conserva su cierre guardado",
                clave[0],
                clave[1],
            )
            cierre_previo = cierre_mes
            decididos.add(clave)
            base_chart = None
            continue

        ganancia = stats[clave]
        ultimo_dia = _last_day(mes.start)
        dias_chart = por_mes.get(clave)

        if not dias_chart:
            # Sin chart en esta pasada. Si el mes ya tenía días reales
            # guardados y el cierre de stats ha cambiado, se recalibran con su
            # misma forma; si no, el mes va solo con su cierre `M` y el
            # relleno `A` se calcula al vuelo en `daily_rows`.
            cierre_mes = _cierre_mes(cierre_previo, ganancia)
            dias_guardados = guardadas.get(clave)
            cierre_guardado = cierres.get(clave)
            necesita = bool(
                dias_guardados
                and cierre_guardado is not None
                and abs(cierre_guardado - cierre_mes) > TOLERANCIA_CIERRE
            )
            recalculado: tuple[list[PriceRow], dict[str, Any]] | None = None
            if necesita:
                base_guardada = _previous_close(
                    guardadas_por_fecha, dias_guardados[0].date
                )
                if base_guardada is not None:
                    recalculado = _recalibrar_mes(
                        mes,
                        dias_guardados,
                        base_guardada,
                        cierre_previo,
                        ganancia,
                        cierre_guardado,
                        ultimo_dia=ultimo_dia,
                        checked_at=checked_at,
                        previo=(prev_months or {}).get(_month_key(clave)),
                    )
            if recalculado is None:
                cierre_previo = _add_plain_month(
                    filas, mes, cierre_previo, ganancia
                )
                if necesita:
                    # No hay forma de repartir el cierre con los días viejos:
                    # el mes queda como `M` + relleno `A`, sin resucitar los
                    # días que ya no cuadran.
                    decididos.add(clave)
            else:
                nuevas, info = recalculado
                for fila in nuevas:
                    filas[fila.date] = fila
                cierre_previo = nuevas[-1].close
                auditoria[_month_key(clave)] = info
                decididos.add(clave)
            base_chart = None
            continue

        completo = dias_chart[-1].date >= ultimo_dia
        siguiente = por_mes.get(_next_month(clave))
        gc, retornos, _frontera = _chart_month(dias_chart, base_chart)

        # El chart solo es comparable con stats si tiene cotización en los dos
        # cierres: el del mes anterior (el `M` que ya está en la serie) y el de
        # este mes. Con un borde de menos, su rentabilidad no es la del mes y
        # no se calibra.
        previo = _prev_month(clave)
        comparable = (
            niveles.get(_last_day(date(previo[0], previo[1], 1))) is not None
            and niveles.get(ultimo_dia) is not None
        )

        n = sum(1 for retorno in retornos if retorno != 0.0)
        if comparable and abs(gc - ganancia) <= TOLERANCIA_SIN_CALIBRAR:
            # Con los dos cierres y el chart ya en el cierre de stats (hasta
            # 0,1 pp) no hay nada que adaptar: sus días se publican como `D`.
            factor: float | None = 1.0
            rechazado = False
        else:
            # Stats manda: si el chart no acaba en su cierre, o le falta
            # alguno de los dos cierres para comparar, se calibran sus días
            # para que el mes acabe exactamente en el cierre mensual. Solo se
            # rechaza si no hay forma matemática de repartir el cierre
            # (ningún día con movimiento o un factor inválido).
            factor = _factor(ganancia, gc, n)
            rechazado = (
                factor is None
                or not math.isfinite(factor)
                or factor <= 0
            )
            if rechazado:
                factor = 1.0

        auditoria[_month_key(clave)] = {
            "stats_pct": round(ganancia, 4),
            "chart_pct": round(gc, 4),
            "factor": round(factor, 6) if factor is not None else 1.0,
            "status": "rejected" if rechazado else "calibrated",
            "complete": completo,
            "checked_at": checked_at,
        }
        decididos.add(clave)

        if rechazado:
            cierre_previo = _add_plain_month(
                filas, mes, cierre_previo, ganancia
            )
            if completo:
                base_chart = dias_chart[-1].equity
            elif base_chart is not None and siguiente:
                base_chart = base_chart * (1 + ganancia / 100)
            else:
                base_chart = None
            continue

        # Un factor de 1 significa que el chart ya cuadraba con stats: no se
        # ha adaptado ningún día. Se publican como `D` (dato de chart sin
        # calibrar), no como `C`.
        tipo_dia = KIND_DAY if factor == 1.0 else KIND_CALIBRATED

        # Mes con chart: un punto por día del chart. El primer punto de una
        # ventana es el cierre del primer día (no se usa el nivel inicial del
        # chart); si el chart empieza a mitad de mes, los días anteriores se
        # rellenan con `A` desde el cierre del mes anterior.
        for fila in _calibrar_dias(
            [punto.date for punto in dias_chart],
            retornos,
            factor,
            cierre_previo,
            ultimo_dia=ultimo_dia,
            tipo_dia=tipo_dia,
        ):
            filas[fila.date] = fila

        cierre_mes = _cierre_mes(cierre_previo, ganancia)
        filas[ultimo_dia] = PriceRow(
            date=ultimo_dia,
            close=cierre_mes,
            kind=KIND_MONTH,
            gain=ganancia,
        )
        if completo:
            base_chart = dias_chart[-1].equity
        elif base_chart is not None and siguiente:
            # Mes incompleto: stats pone el cierre `M` y el mes siguiente se
            # mide desde ese cierre, conservando el primer punto del chart.
            base_chart = base_chart * (1 + ganancia / 100)
        else:
            base_chart = None
        cierre_previo = cierre_mes

    # Se conservan los días reales de chart (`C`/`D`) de los meses que esta
    # pasada no ha podido reconstruir. El cierre `M` y la base no se tocan
    # nunca: un día guardado nunca sustituye a esos dos.
    for fila in historial:
        if fila.kind not in (KIND_CALIBRATED, KIND_DAY):
            continue
        if fila.date >= today:
            continue
        clave = (fila.date.year, fila.date.month)
        if clave in decididos:
            continue
        existente = filas.get(fila.date)
        if existente is not None and existente.kind in (KIND_BASE, KIND_MONTH):
            continue
        ganancia = fila.gain
        if ganancia is None:
            cierre_anterior = _previous_close(filas, fila.date)
            if cierre_anterior is not None:
                ganancia = _gain_from_close(fila.close, cierre_anterior)
        filas[fila.date] = PriceRow(
            date=fila.date, close=fila.close, kind=fila.kind, gain=ganancia
        )

    # Mes en curso: solo los días del chart, sin calibrar. Sus stats no se
    # usan: el MTD no es un cierre, así que no hay cierre que aplicar hasta
    # que el mes termine.
    dias_actual = por_mes.get(clave_actual)
    # Sin el cierre del mes anterior no hay base correcta para los días del
    # mes en curso: la serie se paraba del día 1 al 5, que es cuando stats
    # trae el cierre. Se estima con el chart: sus retornos diarios sí están,
    # se publican sus días que falten (como `D`) y el nivel se sigue
    # encadenando; el día 5 se sustituye por el cierre exacto. La excepción
    # es el primer mes de la serie, que arranca sobre 100.
    anterior_actual = _prev_month(clave_actual)
    hay_previo = anterior_actual in stats or (
        (meses[0].start.year, meses[0].start.month) == clave_actual
    )
    dias_previos = por_mes.get(anterior_actual) or []
    if not hay_previo and dias_previos:
        estimacion = _estimar_mes_previo(
            filas,
            dias_previos,
            niveles,
            cierre_previo,
            base_chart,
            anterior_actual,
        )
        if estimacion is not None:
            filas_previas, cierre_previo = estimacion
            for fila in filas_previas:
                filas[fila.date] = fila
            base_chart = dias_previos[-1].equity
            hay_previo = True
    if dias_actual and hay_previo:
        # El chart del mes en curso no necesita la rentabilidad mensual: sus
        # días son `D` sin calibrar, aunque stats todavía no traiga el mes
        # actual. Se mide desde la base que dejó el último mes cerrado.
        _, retornos, _frontera = _chart_month(dias_actual, base_chart)
        acumulado = cierre_previo
        cierre_anterior = cierre_previo
        for punto, retorno in zip(dias_actual, retornos, strict=False):
            acumulado *= 1 + retorno
            cierre = round(acumulado, 4)
            filas[punto.date] = PriceRow(
                date=punto.date,
                close=cierre,
                kind=KIND_DAY,
                gain=_gain_from_close(cierre, cierre_anterior),
            )
            cierre_anterior = cierre
        decididos.add(clave_actual)

    return SeriesBuild(
        rows=[filas[fecha] for fecha in sorted(filas)], months=auditoria
    )


def daily_rows(rows: Sequence[PriceRow], today: date) -> list[PriceRow]:
    """Devuelve las filas con un punto por cada día de los meses cerrados.

    Portfolio Performance empieza a dibujar cada serie en su primera
    cotización dentro del periodo. Con dos puntos por mes (día 1 y cierre),
    las ventanas que PP ancla a mitad de mes (1 año, 3 años) seguían
    empezando en el día 1 siguiente. Esta rejilla las cubre también.

    Los meses con días de chart (`C`/`D`) ya traen su propia rejilla diaria:
    no se rellenan por dentro. La única excepción es el hueco inicial de un
    mes frontera (el primero con chart): los días anteriores al primer `C` se
    rellenan con `A` desde el cierre del mes anterior.

    El mes en curso no se calibra ni se rellena salvo ese hueco inicial: sus
    días todavía pueden cambiar y PP no reescribe fechas antiguas.

    Las filas inventadas llevan kind = "fill" y solo existen para el HTML:
    nunca se guardan en `data/series/<id>.json`.
    """
    ordenadas = sorted(rows, key=lambda fila: fila.date)
    if not ordenadas:
        return []

    clave_actual = (today.year, today.month)
    por_fecha: dict[date, PriceRow] = {fila.date: fila for fila in ordenadas}

    # Primer día calibrado (`C`) de cada mes: a partir de ahí no se interpola.
    # Los meses con solo `D` tampoco se rellenan (son muestras del mes en
    # curso o datos antiguos); la única excepción es el hueco inicial de un
    # mes frontera, que sí llega a tener `C`.
    primer_dia_c: dict[tuple[int, int], date] = {}
    meses_con_d: set[tuple[int, int]] = set()
    for fila in ordenadas:
        clave = (fila.date.year, fila.date.month)
        if fila.kind == KIND_CALIBRATED:
            anterior = primer_dia_c.get(clave)
            if anterior is None or fila.date < anterior:
                primer_dia_c[clave] = fila.date
        elif fila.kind == KIND_DAY:
            meses_con_d.add(clave)

    for anterior, siguiente in zip(ordenadas, ordenadas[1:], strict=False):
        dias = (siguiente.date - anterior.date).days
        if dias < 2:
            continue
        for paso in range(1, dias):
            fecha = anterior.date + timedelta(days=paso)
            clave = (fecha.year, fecha.month)
            if clave in primer_dia_c:
                if fecha >= primer_dia_c[clave]:
                    continue
            elif clave in meses_con_d:
                continue
            elif clave == clave_actual:
                continue
            if clave > clave_actual:
                continue
            por_fecha[fecha] = PriceRow(
                date=fecha,
                close=_interpolar(anterior.close, siguiente.close, paso, dias),
                kind=KIND_FILL,
            )

    return [por_fecha[fecha] for fecha in sorted(por_fecha)]


# ---------------------------------------------------------------------- #
# Ayudantes internos
# ---------------------------------------------------------------------- #
def _normalizar_chart(
    chart: Iterable[ChartPoint] | None,
) -> list[ChartPoint]:
    """Ordena y valida los puntos recibidos; None o vacío = sin chart."""
    if not chart:
        return []
    puntos = sorted(chart, key=lambda punto: punto.date)
    anterior: date | None = None
    for punto in puntos:
        if not punto.equity > 0:
            raise SeriesError("el chart tiene un nivel no positivo")
        if anterior is not None and punto.date <= anterior:
            raise SeriesError("el chart tiene fechas duplicadas o desordenadas")
        anterior = punto.date
    return puntos


def _chart_by_month(
    puntos: Sequence[ChartPoint],
) -> tuple[dict[tuple[int, int], list[ChartPoint]], dict[tuple[int, int], float]]:
    """Agrupa los puntos por mes y deja el último nivel de cada mes."""
    por_mes: dict[tuple[int, int], list[ChartPoint]] = {}
    for punto in puntos:
        por_mes.setdefault((punto.date.year, punto.date.month), []).append(punto)
    ultimo = {
        clave: lista[-1].equity
        for clave, lista in por_mes.items()
        if lista
    }
    return por_mes, ultimo


def _chart_month(
    dias: Sequence[ChartPoint], cierre_anterior: float | None
) -> tuple[float, list[float], bool]:
    """Retorno del mes, retornos diarios y si es un mes frontera.

    `cierre_anterior` es el último nivel del mes anterior en el chart. Si no
    existe, el primer punto de la ventana no se usa como nivel: el primer día
    se deja plano y se devuelve `frontera=True`.
    """
    if not dias:
        return 0.0, [], False
    if cierre_anterior is not None and cierre_anterior > 0:
        retornos: list[float] = []
        anterior = cierre_anterior
        for punto in dias:
            retornos.append(punto.equity / anterior - 1)
            anterior = punto.equity
        return (dias[-1].equity / cierre_anterior - 1) * 100, retornos, False

    # Frontera: el primer punto ya trae el movimiento del primer día y no hay
    # cierre del mes anterior. No se usa el nivel inicial del chart; el primer
    # día se queda plano y el resto conserva su forma.
    primera = dias[0].equity
    retornos = [0.0]
    anterior = primera
    for punto in dias[1:]:
        retornos.append(punto.equity / anterior - 1)
        anterior = punto.equity
    return (dias[-1].equity / primera - 1) * 100, retornos, True


def _estimar_mes_previo(
    filas: Mapping[date, PriceRow],
    dias_previos: Sequence[ChartPoint],
    niveles: Mapping[date, float],
    cierre_previo: float,
    base_chart: float | None,
    mes_previo: tuple[int, int],
) -> tuple[list[PriceRow], float] | None:
    """Días y cierre estimados con el chart de un mes que stats todavía no trae.

    Sirve para no parar la serie del día 1 al 5 de cada mes, cuando el cierre
    oficial del mes anterior aún no ha salido: se publican sus días que falten
    (marcados `D`, dato de chart sin calibrar) y el nivel se sigue encadenando
    con los retornos del chart. Cuando llega el cierre de stats, el mes se
    recalibra como cualquier otro mes cerrado.

    Se encadena desde lo último publicado:

    * si el mes tiene días publicados (`D`), desde el último de ellos y su
      nivel de chart (el nivel del chart no es un precio: solo valen sus
      retornos);
    * si no tiene ninguno (mes que no llegó a ser el mes en curso), desde el
      cierre del último mes cerrado y el nivel que dejó el chart.

    Devuelve las filas nuevas y el cierre estimado del mes, o None si no hay
    con qué encadenar (sin puntos de chart, sin nivel del chart en el último
    cierre publicado o sin ningún punto posterior); en ese caso se sigue
    esperando al cierre, como antes.
    """
    if not dias_previos:
        return None
    # El último cierre publicado **antes del mes en curso**. Los días del mes
    # en curso que ya estén publicados no sirven de ancla: se recalculan.
    anteriores = [
        fecha for fecha in filas if (fecha.year, fecha.month) <= mes_previo
    ]
    if not anteriores:
        return None
    ultima_fecha = max(anteriores)
    clave_ultima = (ultima_fecha.year, ultima_fecha.month)

    if clave_ultima == mes_previo:
        inicio = niveles.get(ultima_fecha)
        pendientes = [punto for punto in dias_previos if punto.date > ultima_fecha]
        if inicio is None or inicio <= 0:
            return None
        acumulado = filas[ultima_fecha].close
    elif clave_ultima == _prev_month(mes_previo):
        if base_chart is None or base_chart <= 0:
            return None
        inicio = base_chart
        pendientes = list(dias_previos)
        acumulado = cierre_previo
    else:
        return None
    if not pendientes and clave_ultima != mes_previo:
        return None

    nuevas: list[PriceRow] = []
    cierre_anterior = acumulado
    anterior = inicio
    for punto in pendientes:
        acumulado *= punto.equity / anterior
        anterior = punto.equity
        cierre = round(acumulado, 4)
        nuevas.append(
            PriceRow(
                date=punto.date,
                close=cierre,
                kind=KIND_DAY,
                gain=_gain_from_close(cierre, cierre_anterior),
            )
        )
        cierre_anterior = cierre
    if not nuevas:
        # El mes ya estaba publicado hasta su último día de chart: solo se
        # necesita su cierre como ancla, no hay filas nuevas que añadir.
        return [], round(acumulado, 4)
    return nuevas, nuevas[-1].close


def _factor(ganancia: float, chart_pct: float, n: int) -> float | None:
    """Factor constante para que el producto del mes acabe en `ganancia`."""
    if n <= 0:
        return None
    try:
        return ((1 + ganancia / 100) / (1 + chart_pct / 100)) ** (1 / n)
    except (OverflowError, ValueError, ZeroDivisionError):
        return None


def _cierre_mes(cierre_previo: float, ganancia: float) -> float:
    """Cierre del mes a partir del anterior y su rentabilidad (4 decimales)."""
    return round(cierre_previo * (1 + ganancia / 100), 4)


def _calibrar_dias(
    fechas: Sequence[date],
    retornos: Sequence[float],
    factor: float,
    cierre_previo: float,
    *,
    ultimo_dia: date,
    tipo_dia: str,
) -> list[PriceRow]:
    """Días de un mes calibrado; el cierre `M` se añade aparte.

    Es el mismo cálculo para el chart y para los días guardados de un mes que
    el chart ya no cubre: un factor constante sobre cada retorno y el último
    día se deja al cierre exacto de stats.
    """
    filas: list[PriceRow] = []
    acumulado = cierre_previo
    cierre_anterior = cierre_previo
    for fecha, retorno in zip(fechas, retornos, strict=False):
        ajustado = 0.0 if retorno == 0.0 else (1 + retorno) * factor - 1
        acumulado *= 1 + ajustado
        if fecha == ultimo_dia:
            continue
        cierre = round(acumulado, 4)
        filas.append(
            PriceRow(
                date=fecha,
                close=cierre,
                kind=tipo_dia,
                gain=_gain_from_close(cierre, cierre_anterior),
            )
        )
        cierre_anterior = cierre
    return filas


def _add_plain_month(
    filas: dict[date, PriceRow],
    mes: MonthGain,
    cierre_previo: float,
    ganancia: float,
) -> float:
    """Añade un mes sin chart: solo el cierre `M`; el relleno va al vuelo.

    No se copia el cierre del mes anterior en el día 1: el relleno `A` de
    `daily_rows` interpola entre ese cierre y el de este mes.
    """
    cierre = _cierre_mes(cierre_previo, ganancia)
    filas[_last_day(mes.start)] = PriceRow(
        date=_last_day(mes.start),
        close=cierre,
        kind=KIND_MONTH,
        gain=ganancia,
    )
    return cierre


def _recalibrar_mes(
    mes: MonthGain,
    dias: Sequence[PriceRow],
    base: float,
    cierre_previo: float,
    ganancia: float,
    cierre_guardado: float,
    *,
    ultimo_dia: date,
    checked_at: str,
    previo: Any,
) -> tuple[list[PriceRow], dict[str, Any]] | None:
    """Recalibra los días guardados de un mes que el chart ya no cubre.

    Mantiene la forma de los días guardados (sus retornos diarios) y aplica un
    factor constante para que el mes acabe en el cierre nuevo de stats: la
    misma regla que con el chart, pero con los días que ya estaban publicados.
    `base` es el cierre guardado anterior al primer día del mes y
    `cierre_guardado` el `M` viejo, que deja ver el movimiento del último día:
    ese movimiento se conserva en el `M` nuevo, como en un mes con chart.

    Devuelve las filas nuevas (días y cierre `M`) y la auditoría del mes, o
    None si no hay forma de repartir el cierre (no se recalibra).
    """
    retornos: list[float] = []
    anterior = base
    for fila in dias:
        retornos.append(fila.close / anterior - 1)
        anterior = fila.close
    n = sum(1 for retorno in retornos if retorno != 0.0)
    chart_pct = (dias[-1].close / base - 1) * 100

    # Movimiento del último día en la serie guardada (entre el último día
    # escrito y el `M`). Se mantiene: la forma del mes no cambia, solo escala.
    ultimo_retorno = cierre_guardado / dias[-1].close - 1
    if ultimo_retorno <= -1:
        return None
    objetivo = ((1 + ganancia / 100) / (1 + ultimo_retorno) - 1) * 100
    factor = _factor(objetivo, chart_pct, n)
    if factor is None or not math.isfinite(factor) or factor <= 0:
        return None

    tipo_dia = KIND_DAY if factor == 1.0 else KIND_CALIBRATED
    filas = _calibrar_dias(
        [fila.date for fila in dias],
        retornos,
        factor,
        cierre_previo,
        ultimo_dia=ultimo_dia,
        tipo_dia=tipo_dia,
    )
    cierre_mes = _cierre_mes(cierre_previo, ganancia)
    filas.append(
        PriceRow(
            date=ultimo_dia,
            close=cierre_mes,
            kind=KIND_MONTH,
            gain=ganancia,
        )
    )

    # Lo que no se puede deducir de los días se conserva de la auditoría
    # anterior si existe: la desviación real del chart y si el mes estaba
    # incompleto.
    anterior_info = previo if isinstance(previo, Mapping) else {}
    try:
        chart_pct_final = float(anterior_info.get("chart_pct"))
    except (TypeError, ValueError):
        # Sin auditoría previa (fichero antiguo) no hay desviación del chart:
        # se deja la rentabilidad que tenía publicado el mes.
        chart_pct_final = (cierre_guardado / base - 1) * 100
    info = {
        "stats_pct": round(ganancia, 4),
        "chart_pct": round(chart_pct_final, 4),
        "factor": round(factor, 6),
        "status": "calibrated",
        "complete": bool(anterior_info.get("complete", True)),
        "checked_at": checked_at,
    }
    return filas, info


def _parse_start(valor: Any) -> date | None:
    """Convierte '2020-03-16T14:53:03.533Z' en date(2020, 3, 16)."""
    if not isinstance(valor, str) or len(valor) < 10:
        return None
    try:
        return date.fromisoformat(valor[:10])
    except ValueError:
        return None


def _parse_timestamp(valor: Any) -> str | None:
    """Devuelve la fecha ISO de un timestamp del chart, o None."""
    fecha = _parse_start(valor)
    return fecha.isoformat() if fecha is not None else None


def _parse_gain(valor: Any) -> float | None:
    """Convierte la rentabilidad a número, descartando booleanos y basura.

    `NaN`, `Infinity` y una pérdida del 100% o más no son cierres válidos: se
    descartan aquí para que no acaben en el JSON (Python escribe `NaN`, que no
    es JSON válido) ni dejen un cierre no positivo que rompa la serie.
    """
    if isinstance(valor, bool) or valor is None:
        return None
    try:
        numero = float(valor)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(numero) or numero <= -100:
        return None
    return numero


def _parse_equity(valor: Any) -> float | None:
    """Convierte el nivel del chart a número positivo."""
    if isinstance(valor, bool) or valor is None:
        return None
    try:
        numero = float(valor)
    except (TypeError, ValueError):
        return None
    if not numero > 0 or not math.isfinite(numero):
        return None
    return numero


def _validar_puntos(pares: Sequence[tuple[str, float]]) -> list[ChartPoint]:
    """Convierte pares (fecha ISO, nivel) y exige fechas crecientes."""
    puntos: list[ChartPoint] = []
    anterior: date | None = None
    for texto, equity in pares:
        fecha = date.fromisoformat(texto)
        if anterior is not None and fecha <= anterior:
            raise SeriesError("el chart tiene fechas duplicadas o no crecientes")
        if not equity > 0:
            raise SeriesError("el chart tiene un nivel no positivo")
        puntos.append(ChartPoint(date=fecha, equity=equity))
        anterior = fecha
    return puntos


def _interpolar(inicio: float, fin: float, paso: int, dias: int) -> float:
    """Valor del día `paso` de un tramo de `dias`, con tasa diaria constante.

    Se interpola en logaritmo (rentabilidad compuesta diaria) para que el
    reparto sea el mismo tanto si el mes sube como si baja, y para que los
    extremos coincidan exactamente con los cierres reales.
    """
    if dias <= 0:
        return round(inicio, 4)
    if inicio > 0 and fin > 0:
        valor = inicio * (fin / inicio) ** (paso / dias)
    else:  # respaldo lineal; el modelo no debería admitir cierres <= 0
        valor = inicio + (fin - inicio) * paso / dias
    return round(valor, 4)


def _previous_close(
    filas: dict[date, PriceRow], fecha: date
) -> float | None:
    """Cierre de la fila real anterior a `fecha`, sin mirar el tipo."""
    anteriores = [fila for fila in filas.values() if fila.date < fecha]
    if not anteriores:
        return None
    return max(anteriores, key=lambda fila: fila.date).close


def _gain_from_close(close: float, previous_close: float) -> float | None:
    """Rentabilidad (%) de un cierre respecto al cierre anterior."""
    if previous_close <= 0:
        return None
    return round((close / previous_close - 1) * 100, 4)


def _last_day(mes: date) -> date:
    """Último día del mes de la fecha dada."""
    ultimo = calendar.monthrange(mes.year, mes.month)[1]
    return date(mes.year, mes.month, ultimo)


def _prev_month(clave: tuple[int, int]) -> tuple[int, int]:
    anio, mes = clave
    if mes == 1:
        return anio - 1, 12
    return anio, mes - 1


def _next_month(clave: tuple[int, int]) -> tuple[int, int]:
    anio, mes = clave
    if mes == 12:
        return anio + 1, 1
    return anio, mes + 1


def _month_key(clave: tuple[int, int]) -> str:
    return f"{clave[0]:04d}-{clave[1]:02d}"
