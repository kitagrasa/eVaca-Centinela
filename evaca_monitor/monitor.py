"""Orquestación: leer carteras, comparar operaciones y avisar."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable, Optional, Sequence

from .client import (
    Blocked,
    EvacaClient,
    EvacaError,
    PrivatePortfolio,
    UserNotFound,
)
from .cooldown import CooldownStore, error_key
from .diff import (
    CAMBIO_MINIMO_POR_DEFECTO,
    diff_snapshots,
    es_cambio_pequeno,
    netear,
    quitar_cambios_pequenos,
    split_adjustment,
)
from .historial import arbitrar, es_pequena
from .models import Adjustment, Asset, Change, EvacaUser, Instrument, Position, Snapshot
from .render import (
    format_weight,
    render_baseline,
    render_problem,
    render_user_changes,
)
from .state import State, UserState

log = logging.getLogger(__name__)


def _ahora_utc() -> str:
    """Instante actual en UTC con la forma que quiere el histórico."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# Cuánto puede separarse el "Invested" de la cartera de la suma de unidades de
# las posiciones leídas antes de sospechar que una de las dos lecturas es vieja.
# En los 71 activos de las carteras que se siguen la diferencia es el redondeo
# (0,000002), así que con estos umbrales no salta nunca en condiciones normales;
# el descuadre que buscamos (la compra perdida del 22/10) era del 3,4%.
DESCUADRE_ABSOLUTO = 0.01
DESCUADRE_RELATIVO = 0.002


def _cuadra(invertido: float, posiciones: dict[int, Position]) -> bool:
    """¿La cartera y la suma de las posiciones dicen lo mismo?"""
    total = sum(p.units for p in posiciones.values())
    tolerancia = max(DESCUADRE_ABSOLUTO, DESCUADRE_RELATIVO * abs(invertido))
    return abs(invertido - total) <= tolerancia


def _activo_canario(assets: dict[str, Asset], turno: int) -> Optional[Asset]:
    """Qué largo se comprueba en esta pasada (el turno lo lleva el estado)."""
    largos = sorted(
        (a for a in assets.values() if not a.is_short), key=lambda a: a.instrument_id
    )
    if not largos:
        return None
    return largos[turno % len(largos)]


def _es_nombre_de_relleno(nombre: str) -> bool:
    """¿Es el texto de emergencia ("Instrumento 8804") y no un nombre real?"""
    return nombre.startswith("Instrumento ")


@dataclass
class UserReport:
    username: str
    user: Optional[EvacaUser]
    changes: list[Change] = field(default_factory=list)
    baseline: bool = False
    error: Optional[str] = None
    requests: int = 0
    # Ajuste proporcional detectado en esta pasada (no es una operación).
    adjustment: Optional[Adjustment] = None
    # Cierres por activo que dijo el histórico en esta pasada. `None` si no se
    # consultó (no hacía falta) o si no contestó.
    closes: Optional[dict[int, int]] = None


class Monitor:
    def __init__(
        self,
        client: EvacaClient,
        state: State,
        *,
        cooldown: Optional[CooldownStore] = None,
        notify: Optional[Callable[[str], None]] = None,
        notify_errors: bool = True,
        error_cooldown_minutes: int = 180,
        quiet_baseline: bool = False,
        min_change_pct: float = CAMBIO_MINIMO_POR_DEFECTO,
    ) -> None:
        self.client = client
        self.state = state
        self.cooldown = cooldown
        self.notify = notify or (lambda _text: None)
        self.notify_errors = notify_errors
        self.error_cooldown_minutes = error_cooldown_minutes
        self.quiet_baseline = quiet_baseline
        # Diferencia mínima de peso (puntos de cartera) para avisar.
        self.min_change_pct = min_change_pct
        # Si el histórico falla de forma rara (bloqueo), no se le insiste en la
        # misma pasada: un reintento por usuario solo empeoraría el bloqueo.
        self._historico_descartado = False
        # El canario comprueba un contrato global de eVaca: basta una vez por
        # pasada, no una por persona.
        self._canario_hecho = False

    # ------------------------------------------------------------------ #
    # Errores
    # ------------------------------------------------------------------ #
    def notify_error(self, message: str, *, key: str) -> bool:
        """Avisa de un problema, como mucho una vez por periodo (por usuario).

        El cooldown va por `key` para que un problema en una persona no silencie
        el de otra. Se olvida en cuanto el problema desaparece, así que el
        siguiente fallo vuelve a avisar de inmediato.
        """
        if not self.notify_errors:
            return False
        if self.cooldown is not None:
            if not self.cooldown.is_ready(key, minutes=self.error_cooldown_minutes):
                log.info(
                    "Aviso de error silenciado (ya se avisó hace poco): %s", key
                )
                return False
        self.notify(render_problem(message))
        if self.cooldown is not None:
            self.cooldown.mark(key)
        return True

    def clear_error(self, key: str) -> None:
        if self.cooldown is not None:
            self.cooldown.forget(key)

    # ------------------------------------------------------------------ #
    # Recorrido
    # ------------------------------------------------------------------ #
    def run(self, usernames: Sequence[str], *, prune: bool = True) -> list[UserReport]:
        reports: list[UserReport] = []
        self._historico_descartado = False
        self._canario_hecho = False
        for username in usernames:
            try:
                report = self._process_user(username)
            except Blocked:
                # Un bloqueo de eVaca (captcha o límite de peticiones) afecta a
                # TODAS las personas, no a una. Se deja subir para que se avise
                # una sola vez, en lugar de repetir el mismo mensaje por cada
                # usuario de la lista.
                raise
            except (UserNotFound, PrivatePortfolio, EvacaError) as exc:
                log.error("%s: %s", username, exc)
                report = UserReport(username=username, user=None, error=str(exc))
                self.notify_error(
                    f"No he podido leer la cartera de {report.username}: {exc}",
                    key=error_key(username),
                )
            else:
                # Si iba bien, olvidamos el error anterior de este usuario.
                self.clear_error(error_key(username))
            reports.append(report)

        if prune:
            self._prune(usernames)

        return reports

    def _prune(self, usernames: Sequence[str]) -> None:
        """Olvida a quien ya no está en la lista de seguimiento."""
        sobrantes = self.state.prune_users(usernames)
        if not sobrantes:
            return
        # Sin nombres: el log de Actions del repositorio público lo lee
        # cualquiera, y el nombre de quien se deja de seguir ya no está en el
        # watchlist actual, así que el enmascarado del workflow no lo cubre.
        log.info(
            "Dejo de seguir a %d usuario(s) (borrado del estado)", len(sobrantes)
        )
        if self.cooldown is not None:
            for slug in sobrantes:
                self.cooldown.forget(error_key(slug))
                self.cooldown.forget(f"baseline:{slug}")

    # ------------------------------------------------------------------ #
    def _process_user(self, username: str) -> UserReport:
        started = self.client.request_count
        # El CID ya está en el estado: no hace falta volver a resolver el
        # nombre en cada pasada. Si el guardado ya no vale (cuenta recreada o
        # borrada), se resuelve y se reintenta una vez.
        previous_state = self.state.user(username)
        user = self._usuario_guardado(username, previous_state)
        if user is None:
            user = self._resolve(username)
        else:
            log.info("%s -> CID %s (guardado)", user.username, user.real_cid)

        # Instante de la foto. Es la marca de agua del histórico: la próxima
        # pasada preguntará por los cierres posteriores a este momento, así que
        # la ventana del histórico y la del diff son la misma.
        foto = _ahora_utc()
        try:
            snapshot = self.fetch_snapshot(user)
        except UserNotFound:
            # El CID guardado apunta a una cuenta que ya no existe: se vuelve
            # a resolver el nombre, una sola vez.
            user = self._resolve(username)
            log.info("%s -> CID %s (resuelto de nuevo)", user.username, user.real_cid)
            snapshot = self.fetch_snapshot(user)
        is_baseline = previous_state is None or not previous_state.baseline_sent
        # Estado antiguo (sin posiciones): no se puede comparar con precisión,
        # así que esta pasada solo sirve para volver a tomar la foto. Comparar
        # unidades a secas daría avisos equivocados (una venta parcial se
        # anunciaría como venta total).
        aprendiendo_posiciones = (
            previous_state is not None and previous_state.needs_positions_baseline
        )

        changes: list[Change] = []
        adjustment: Optional[Adjustment] = None
        closes: Optional[dict[int, int]] = None
        if (
            previous_state is not None
            and previous_state.assets
            and not aprendiendo_posiciones
        ):
            previous = Snapshot(user=previous_state.user, assets=dict(previous_state.assets))
            # Se avisa del NETO de cada activo: comprar 5 y vender 5 entre dos
            # pasadas no es nada que copiar; comprar 5 y vender 4 es una compra
            # parcial de 1. En los largos el diff ya da un solo cambio por
            # activo (compara totales); en los cortos junta las posiciones.
            changes = netear(diff_snapshots(previous, snapshot))
            # El ajuste proporcional se busca ANTES de descartar los cambios que
            # no llegan al umbral: esas milésimas son justo la prueba de que el
            # movimiento es un ajuste de toda la cartera. Si se quitan primero,
            # el detector solo ve los que quedan, pierde el factor común y el
            # resto sale como operaciones (07/12/2026: TLT 16,78% y ETOR 4,64%
            # anunciados como COMPRA PARCIAL tras un reajuste del 0,0066%).
            changes, adjustment = split_adjustment(
                changes,
                total_positions=len(previous.assets),
                total_assets=len(previous.instrument_ids),
            )
            # Ya sin el ajuste, fuera los cambios que no llegan al umbral de
            # aviso (`alerts.min_change_pct`, 1 punto de peso por defecto),
            # sea subida o bajada; también los activos nuevos y los que
            # desaparecen si su peso no llega. Se guarda igualmente la foto
            # nueva, así que no se repiten en la pasada siguiente.
            pequenos = [
                change
                for change in changes
                if es_cambio_pequeno(change, umbral=self.min_change_pct)
            ]
            if pequenos:
                changes = quitar_cambios_pequenos(
                    changes, umbral=self.min_change_pct
                )
                log.info(
                    "%s: %d cambio(s) por debajo de %.2f puntos descartado(s): %s",
                    user.username,
                    len(pequenos),
                    self.min_change_pct,
                    ", ".join(
                        f"{c.instrument_id} {format_weight(c.weight_before)}"
                        f" -> {format_weight(c.weight_after)}"
                        for c in pequenos
                    ),
                )
            # El histórico solo hace falta para arbitrar una bajada pequeña
            # (<1% del activo): es lo único que puede descartar. Con el umbral
            # de 1 punto y la cartera normalizada a 100 no suele haber
            # candidatas; si se baja el umbral, se pedirá aquí.
            if any(es_pequena(change) for change in changes):
                closes = self._historico(user, previous_state.history_since)
                if closes is not None:
                    antes_del_arbitro = len(changes)
                    changes = arbitrar(changes, closes)
                    if len(changes) != antes_del_arbitro:
                        log.info(
                            "%s: %d bajada(s) pequeña(s) descartadas: el histórico no "
                            "tiene ningún cierre que las respalde",
                            user.username,
                            antes_del_arbitro - len(changes),
                        )

        # El estado guarda SOLO la foto actual: se asigna, no se acumula. Lo
        # que ya no está en la cartera desaparece del fichero.
        new_state = self.state.upsert_user(user)
        new_state.assets = dict(snapshot.assets)
        new_state.needs_positions_baseline = False
        new_state.history_since = foto
        # El canario mira un activo distinto en cada pasada; el turno va en el
        # estado para que no dependa de a qué hora caiga la ejecución.
        new_state.canario = (previous_state.canario if previous_state else 0) + 1

        # Un activo que ha desaparecido (VENTA) ya no está en la foto, así que
        # su nombre solo puede venir de la caché. Si no está (pasó el
        # 21/10/2026: el aviso decía "Instrumento 1118" en vez de Berkshire),
        # se pide ahora: una petición y queda cacheado para siempre.
        con_cambios = {change.instrument_id for change in changes}
        for instrument_id in con_cambios:
            self._ensure_instrument(instrument_id)

        labels = {
            iid: self.state.instrument_label(iid)
            for iid in snapshot.instrument_ids | con_cambios
        }

        if is_baseline:
            if not self.quiet_baseline:
                self.notify(render_baseline(user, snapshot, instrument_labels=labels))
            new_state.baseline_sent = True
            log.info("%s: línea base establecida", user.username)
        elif aprendiendo_posiciones:
            log.info(
                "%s: estado antiguo sin posiciones; se toma la foto nueva sin "
                "avisar (la próxima pasada ya compara posición a posición)",
                user.username,
            )
        elif changes:
            self.notify(
                render_user_changes(user, changes, instrument_labels=labels)
            )
            log.info("%s: %s operación(es) notificadas", user.username, len(changes))
            if adjustment is not None:
                log.info(
                    "%s: además, ajuste proporcional del %.2f%% en %d activo(s) "
                    "(no se avisa como operación)",
                    user.username,
                    adjustment.percentage,
                    adjustment.positions,
                )
        elif adjustment is not None:
            # Solo hubo ajuste: no hay compras ni ventas que avisar.
            log.info(
                "%s: ajuste proporcional del %.2f%% en %d activo(s) (sin aviso)",
                user.username,
                adjustment.percentage,
                adjustment.positions,
            )
        else:
            log.info("%s: sin operaciones", user.username)

        return UserReport(
            username=user.username,
            user=user,
            changes=changes,
            baseline=is_baseline,
            requests=self.client.request_count - started,
            adjustment=adjustment,
            closes=closes,
        )

    # ------------------------------------------------------------------ #
    def _historico(
        self,
        user: EvacaUser,
        since: Optional[str],
    ) -> Optional[dict[int, int]]:
        """Cierres por activo desde `since`, o `None` si no se puede usar.

        Se pide **una vez por persona y pasada** (no por activo) y cubre toda la
        cartera. Si no hay marca de agua (estado recién migrado) o el histórico
        no contesta, se devuelve `None` y la pasada sigue como antes: el
        histórico nunca puede tumbar un aviso ni callar una compra.
        """
        if not since:
            log.info(
                "%s: sin marca de agua del histórico; se decide como antes",
                user.username,
            )
            return None

        if self._historico_descartado:
            return None

        try:
            cierres = self.client.get_history_closes(user.real_cid, since)
        except Blocked as exc:
            # Un bloqueo no se reintenta por usuario: sería peor. Se deja de
            # pedir el histórico en esta pasada (el resto de peticiones ya
            # avisarán si eVaca está bloqueando de verdad).
            self._historico_descartado = True
            log.warning(
                "%s: histórico bloqueado (%s); no se vuelve a pedir en esta pasada",
                user.username,
                exc,
            )
            return None
        except EvacaError as exc:
            log.warning(
                "%s: histórico de cierres no disponible (%s); se decide como antes",
                user.username,
                exc,
            )
            return None

        log.info(
            "%s: histórico desde %s -> %s",
            user.username,
            since,
            ", ".join(f"{iid}x{n}" for iid, n in sorted(cierres.items()))
            or "sin cierres",
        )
        return cierres

    # ------------------------------------------------------------------ #
    def _usuario_guardado(
        self, username: str, previous_state: Optional[UserState]
    ) -> Optional[EvacaUser]:
        """Devuelve el usuario con los CID guardados, si se puede reutilizar.

        Ahorra una petición por persona y pasada. El nombre visible sigue
        siendo el de la watchlist; solo se reutilizan los identificadores. Si
        el estado no los tiene (primera vez o versión antigua), se resuelve.
        """
        if previous_state is None:
            return None
        datos = previous_state.user
        if not datos.real_cid:
            return None
        return EvacaUser(
            username=username.strip(),
            gcid=datos.gcid,
            real_cid=datos.real_cid,
            demo_cid=datos.demo_cid,
        )

    def _resolve(self, username: str) -> EvacaUser:
        data = self.client.resolve_username(username)
        # El nombre de referencia es el de la watchlist: no se sustituye por el
        # que publica el sitio (05/11/2026, la cabecera mostraba el nombre real
        # de la persona en vez de su usuario).
        return EvacaUser(
            username=username.strip(),
            gcid=int(data["gcid"]),
            real_cid=int(data["realCid"] if "realCid" in data else data["realCID"]),
            demo_cid=data.get("demoCid") or data.get("demoCID"),
        )

    def fetch_snapshot(self, user: EvacaUser) -> Snapshot:
        """Lee la cartera y resume cada activo en (unidades, lado, pesos).

        En los **largos** basta con el `Invested` de la cartera, que es
        exactamente la suma de unidades de las posiciones: una sola petición
        para toda la cartera, sin pedir las posiciones activo a activo. En los
        **cortos** no está comprobado que `Invested` sea la suma de unidades, así
        que se siguen leyendo las posiciones (una petición por activo en corto).
        De cada fila se guardan los dos pesos: `Invested` (para el umbral de
        aviso, no se mueve con el mercado) y `Value` (el que se enseña).
        """
        cid = user.real_cid
        portfolio = self.client.get_portfolio(cid)
        rows = portfolio.get("AggregatedPositions") or []

        assets: dict[str, Asset] = {}
        for row in rows:
            try:
                instrument_id = int(row["InstrumentID"])
            except (KeyError, TypeError, ValueError):
                log.warning("Activo ilegible: %s", row)
                continue

            direction = str(row.get("Direction") or "Buy")
            invested_pct = float(row.get("Invested") or 0.0)
            value_pct = float(row.get("Value") or 0.0)
            key = f"{instrument_id}:{direction}"
            corto = direction.strip().lower() == "sell"

            if corto:
                posiciones = self._positions_of(cid, instrument_id, direction)
                total = None
            else:
                # Sin pedir posiciones: el total es el propio `Invested`.
                posiciones = {}
                total = invested_pct

            anteriores = assets.get(key)
            if anteriores is None:
                assets[key] = Asset(
                    instrument_id=instrument_id,
                    direction=direction,
                    positions=posiciones,
                    invested_pct=invested_pct,
                    total=total,
                    value_pct=value_pct,
                )
            else:
                # Caso raro: dos filas del mismo activo y lado. Se juntan.
                juntas = dict(anteriores.positions)
                for position_id, position in posiciones.items():
                    previa = juntas.get(position_id)
                    juntas[position_id] = (
                        position
                        if previa is None
                        else Position(previa.position_id, previa.units + position.units)
                    )
                assets[key] = Asset(
                    instrument_id=instrument_id,
                    direction=direction,
                    positions=juntas,
                    invested_pct=anteriores.invested_pct + invested_pct,
                    total=anteriores.units + (total if total is not None else 0.0),
                    value_pct=(anteriores.value_pct or 0.0) + value_pct,
                )

            self._ensure_instrument(instrument_id)

        if not self._canario_hecho:
            anterior = self.state.user(user.slug)
            self._canario_hecho = self._canario(
                cid, assets, anterior.canario if anterior is not None else 0
            )
        return Snapshot(user=user, assets=assets)

    def _canario(self, cid: int, assets: dict[str, Asset], turno: int) -> bool:
        """Comprueba, en UN largo, que `Invested` sigue siendo las unidades.

        La detección se apoya en que el `Invested` de la cartera es la suma de
        unidades de las posiciones y no se mueve con el mercado (71 de 71
        activos, comprobado también con una sesión entera, dos ajustes y varias
        compras). Es un contrato no documentado: si eVaca lo cambiara, los avisos
        saldrían mal. En cada pasada se pide un activo distinto y se comprueba;
        si no cuadra, queda un aviso bien visible en el log.

        Devuelve True si ha llegado a comprobar algo. El contrato es global, así
        que basta con una comprobación por pasada (no una por persona); el
        activo elegido rota con el turno guardado en el estado.
        """
        elegido = _activo_canario(assets, turno)
        if elegido is None:
            return False
        posiciones = self._positions_of(cid, elegido.instrument_id, elegido.direction)
        if _cuadra(elegido.units, posiciones):
            log.info(
                "Canario: el activo %s cuadra (%.6f)",
                elegido.instrument_id,
                elegido.units,
            )
            return True

        # Antes de dar la alarma, una lectura sin caché: puede ser una copia
        # vieja del CDN y no que eVaca haya cambiado nada.
        posiciones = self._positions_of(
            cid, elegido.instrument_id, elegido.direction, sin_cache=True
        )
        if _cuadra(elegido.units, posiciones):
            log.info(
                "Canario: el activo %s cuadra en la segunda lectura",
                elegido.instrument_id,
            )
            return True

        log.warning(
            "Canario: el activo %s NO cuadra (cartera %.6f, posiciones %.6f). "
            "Si se repite con otros activos, eVaca ha cambiado lo que significa "
            "Invested: hay que volver al modo de posiciones.",
            elegido.instrument_id,
            elegido.units,
            sum(p.units for p in posiciones.values()),
        )
        return True

    def _positions_of(
        self,
        cid: int,
        instrument_id: int,
        direction: str,
        *,
        sin_cache: bool = False,
    ) -> dict[int, Position]:
        """Las posiciones abiertas de ese lado, con su identificador.

        eVaca publica `Amount` en positivo también en los cortos, así que la
        distinción largo/corto se hace por `IsBuy`. Si un activo tuviera a la
        vez posiciones largas y cortas, cada lado se cuenta por separado.

        Se guarda una entrada por `PositionID` porque es lo que permite saber
        si una compra ha abierto una posición nueva o si ha ampliado una que ya
        existía. Si el mismo identificador apareciera dos veces (no debería),
        las unidades se suman en vez de pisarse.
        """
        payload = self.client.get_positions(
            cid, instrument_id, sin_cache=sin_cache
        )
        quiere_buy = direction.strip().lower() != "sell"
        posiciones: dict[int, Position] = {}
        for raw in payload.get("PublicPositions") or []:
            try:
                if bool(raw.get("IsBuy", True)) != quiere_buy:
                    continue
                position_id = int(raw["PositionID"])
                units = float(raw.get("Amount") or 0.0)
            except (KeyError, TypeError, ValueError):
                log.warning("Posición ilegible en %s: %s", instrument_id, raw)
                continue
            previa = posiciones.get(position_id)
            posiciones[position_id] = Position(
                position_id=position_id,
                units=units if previa is None else previa.units + units,
            )
        return posiciones

    def _ensure_instrument(self, instrument_id: int) -> None:
        """Descarga el nombre del activo si aún no lo tenemos.

        Si el catálogo contesta sin nombre, NO se cachea el hueco "Instrumento
        N": se reintenta en la siguiente pasada. Antes se guardaba ese texto
        como si fuera el nombre y el aviso se quedaba con "Instrumento 8804"
        para siempre, aunque el catálogo sí tuviera "Sandisk Corp/DE (SNDK)".
        """
        cacheado = self.state.instruments.get(instrument_id)
        if cacheado is not None and not _es_nombre_de_relleno(cacheado.name):
            return
        try:
            raw = self.client.get_instrument(instrument_id)
        except EvacaError as exc:
            log.warning("Sin metadatos para %s: %s", instrument_id, exc)
            return
        if not raw:
            return
        nombre = str(raw.get("InstrumentDisplayName") or "").strip()
        if not nombre:
            log.warning(
                "El catálogo no da nombre para %s: se reintentará en la próxima pasada",
                instrument_id,
            )
            return
        self.state.instruments[instrument_id] = Instrument(
            instrument_id=int(raw.get("InstrumentID", instrument_id)),
            name=nombre,
            symbol=str(raw.get("SymbolFull") or ""),
        )
