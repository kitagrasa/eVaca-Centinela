"""Modelos de datos del monitor.

La pieza clave es `Asset`: lo mínimo que hay que recordar de un activo para
detectar operaciones sin falsos positivos. Ver el comentario de esa clase.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional

# La dirección del sitio no está en el código: la resuelve `destino` a partir
# del secreto DESTINO_BASE. Así este repositorio (público) no la contiene.
from . import destino

# Cuántos decimales se conservan de las unidades. eVaca publica las unidades
# con 6 decimales; 8 da margen de sobra y hace que la comparación sea exacta
# (evita diferencias de 1e-15 al sumar muchas posiciones en distinto orden).
UNITS_DECIMALS = 8

# Cuántos decimales se enseñan del peso en el mensaje. Ya no decide por sí solo
# si un cambio se avisa: lo corta `diff.CAMBIO_MINIMO_POR_DEFECTO` (1 punto
# de peso de la cartera, configurable en watchlist.yml). Ver
# `diff.quitar_cambios_pequenos` (se aplica después del detector de ajustes).
PESO_DECIMALES = 2


@dataclass(frozen=True)
class EvacaUser:
    """Usuario de eVaca resuelto a partir de su nombre de usuario.

    El nombre que se enseña en los avisos es **siempre el de la watchlist**
    (`username`), no el nombre real que publica el sitio: es el nombre con el
    que el usuario identifica a cada trader (pedido el 05/11/2026). Por eso no
    se leen ni se guardan `firstName`, `lastName` ni `allowDisplayFullName` de
    la API.

    A propósito tampoco se guarda la foto de perfil (`avatars` de la API): no
    se usa en ningún mensaje y su URL lleva el dominio del sitio, justo lo que
    el estado (privado) y el código (público) no deben arrastrar. Los estados
    viejos pueden traer esos campos: `from_dict` los ignora.
    """

    username: str
    gcid: int
    real_cid: int
    demo_cid: Optional[int] = None

    @property
    def slug(self) -> str:
        """Forma canónica del usuario: minúsculas.

        eVaca redirige /people/UsuarioEjemplo a /people/usuarioejemplo, así
        que usamos siempre minúsculas tanto en los enlaces como en el estado.
        """
        return self.username.lower()

    @property
    def display_name(self) -> str:
        """El nombre de referencia: el usuario tal como está en la watchlist."""
        return self.username

    @property
    def portfolio_url(self) -> str:
        """La URL pública de su cartera, o "" si no hay destino configurado.

        Vacía (y no a medias) para que el aviso salga sin enlace en vez de con
        uno roto cuando falta el secreto DESTINO_BASE.
        """
        return destino.perfil(self.slug)

    def to_dict(self) -> dict[str, Any]:
        return {
            "username": self.username,
            "slug": self.slug,
            "gcid": self.gcid,
            "real_cid": self.real_cid,
            "demo_cid": self.demo_cid,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "EvacaUser":
        return cls(
            username=data["username"],
            gcid=int(data["gcid"]),
            real_cid=int(data["real_cid"]),
            demo_cid=data.get("demo_cid"),
        )


@dataclass(frozen=True)
class Instrument:
    """Activo (instrumento) de eVaca, solo para ponerle nombre a los avisos."""

    instrument_id: int
    name: str
    symbol: str = ""

    @property
    def label(self) -> str:
        if self.symbol and self.symbol.lower() != self.name.lower():
            return f"{self.name} ({self.symbol})"
        return self.name

    def to_dict(self) -> dict[str, Any]:
        return {
            "instrument_id": self.instrument_id,
            "name": self.name,
            "symbol": self.symbol,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Instrument":
        return cls(
            instrument_id=int(data["instrument_id"]),
            name=data.get("name") or f"Instrumento {data['instrument_id']}",
            symbol=data.get("symbol", ""),
        )


@dataclass(frozen=True)
class Position:
    """Una posición abierta de un activo, tal como la publica eVaca.

    De todo lo que devuelve el endpoint público de posiciones solo se guardan
    dos cosas:

    * `position_id`: el identificador que eVaca da **a cada operación**. Es lo
      que permite distinguir "ha abierto una posición que no tenía" de "ha
      metido más dinero en una que ya tenía". Sin él, dos compras distintas se
      ven como un solo montón de unidades y no hay forma de saber si lo que ha
      pasado es una compra nueva o una ampliación.
    * `units` (`Amount`): cuántas unidades tiene esa posición. Sumando las
      posiciones sale el total del activo, que es lo que **solo cambia cuando
      el usuario opera**: el precio del activo no lo toca, ni el del resto de
      la cartera.

    A propósito NO se guarda nada más: ni precios de entrada, ni fechas de
    apertura, ni ganancias, ni apalancamiento.
    """

    position_id: int
    units: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "position_id": self.position_id,
            "units": round(self.units, UNITS_DECIMALS),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Position":
        return cls(
            position_id=int(data["position_id"]),
            units=float(data.get("units") or 0.0),
        )


@dataclass(frozen=True)
class Asset:
    """Lo que recordamos de cada activo (y lado) de la cartera.

    Sus unidades totales, que es lo único que decide si hubo operación. Se
    pueden saber de dos maneras:

    * `total` (modo cartera, el normal): el campo `Invested` del agregado de la
      cartera es **exactamente la suma de unidades de las posiciones** — en los
      71 activos de las carteras que se siguen cuadra al céntimo — y no se mueve
      con el mercado. Con eso basta y no hace falta pedir las posiciones: una
      petición por persona en vez de una por activo.
    * `positions` (una entrada por operación abierta): la vía de siempre, que
      se sigue usando en los **cortos**, donde no está comprobado que
      `Invested` sea la suma de unidades, y para los estados antiguos.

    `direction` ("Buy"/"Sell") dice si el activo está en largo o en corto.
    `invested_pct` es el peso de `Invested` (en el modo cartera, el mismo
    número que `total`): con él se mide el umbral de aviso y no cambia con el
    mercado. `value_pct` es el peso de `Value` (valor de mercado, normalizado
    por eVaca a 100): es el que se enseña en los avisos. Los estados anteriores
    no lo guardaban, así que puede ser `None`.
    """

    instrument_id: int
    direction: str
    positions: dict[int, Position] = field(default_factory=dict)
    invested_pct: float = 0.0
    # Unidades totales cuando no se leen las posiciones. `None` = se suman.
    total: Optional[float] = None
    value_pct: Optional[float] = None

    @property
    def key(self) -> str:
        """Clave estable en el estado: un activo puede estar en largo y en corto."""
        return f"{self.instrument_id}:{self.direction}"

    @property
    def is_short(self) -> bool:
        return self.direction.strip().lower() == "sell"

    @property
    def units(self) -> float:
        """Total de unidades del activo: el total o la suma de sus posiciones."""
        if self.total is not None:
            return self.total
        return sum(p.units for p in self.positions.values())

    @property
    def por_posiciones(self) -> bool:
        """¿Las unidades salen de las posiciones (cortos / estados antiguos)?"""
        return bool(self.positions) or self.total is None

    def to_dict(self) -> dict[str, Any]:
        return {
            "instrument_id": self.instrument_id,
            "direction": self.direction,
            "units": round(self.units, UNITS_DECIMALS),
            "invested_pct": round(self.invested_pct, 4),
            "value_pct": (
                round(self.value_pct, 4) if self.value_pct is not None else None
            ),
            "positions": [
                position.to_dict()
                for position in sorted(
                    self.positions.values(), key=lambda p: p.position_id
                )
            ],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Asset":
        raw_positions = data.get("positions") or []
        positions = {
            position.position_id: position
            for position in (Position.from_dict(item) for item in raw_positions)
        }
        # Sin posiciones guardadas, el total está en `units` (el estado nuevo
        # guarda solo el total; el antiguo, también, y así se migra sin perder
        # el dato).
        total: Optional[float] = None
        if not positions and data.get("units") is not None:
            total = float(data["units"])
        return cls(
            instrument_id=int(data["instrument_id"]),
            direction=str(data.get("direction") or "Buy"),
            positions=positions,
            invested_pct=float(data.get("invested_pct") or 0.0),
            value_pct=(
                float(data["value_pct"]) if data.get("value_pct") is not None else None
            ),
            total=total,
        )


@dataclass
class Snapshot:
    """Foto de la cartera de un usuario en un momento dado."""

    user: EvacaUser
    assets: dict[str, Asset] = field(default_factory=dict)

    @property
    def instrument_ids(self) -> set[int]:
        return {a.instrument_id for a in self.assets.values()}


@dataclass(frozen=True)
class Change:
    """Una operación detectada en un activo."""

    kind: str  # opened | increased | reduced | closed
    instrument_id: int
    direction: str
    before: Optional[Asset] = None
    after: Optional[Asset] = None
    # El activo no existía en la cartera antes de este cambio.
    instrument_was_new: bool = False
    # El activo se queda sin ninguna posición (de este lado) después del cambio.
    instrument_now_empty: bool = False
    # Identificador de la posición de eVaca a la que se refiere la operación.
    position_id: Optional[int] = None

    @property
    def asset(self) -> Asset:
        asset = self.after or self.before
        assert asset is not None
        return asset

    @property
    def is_short(self) -> bool:
        return self.asset.is_short

    @property
    def is_partial(self) -> bool:
        """¿La compra o la venta ha sido parcial?

        * abrir una posición de un activo del que **ya tenía algo** (porque
          antes abrió otra operación) es una **compra parcial**: está metiendo
          más dinero en algo que ya estaba en su cartera;
        * añadir unidades a una posición abierta es una **compra parcial**;
        * quitar unidades de una posición abierta es una **venta parcial**;
        * cerrar una posición es una venta, parcial si le quedan otras
          posiciones abiertas del mismo activo y lado.
        """
        if self.kind == "opened":
            return self.before is not None
        if self.kind in ("increased", "reduced"):
            return True
        if self.kind == "closed":
            # Si no queda nada del activo, la venta ha sido total.
            if self.after is not None and self.after.positions:
                return True
            return self.instrument_now_empty is False
        return False

    @property
    def weight_before(self) -> Optional[float]:
        """Peso de `Invested` antes del cambio (el que mide el umbral)."""
        return self.before.invested_pct if self.before else None

    @property
    def weight_after(self) -> Optional[float]:
        """Peso de `Invested` después del cambio (el que mide el umbral)."""
        return self.after.invested_pct if self.after else None

    @property
    def value_before(self) -> Optional[float]:
        """Peso de `Value` antes del cambio (el que se enseña en el aviso)."""
        return self.before.value_pct if self.before else None

    @property
    def value_after(self) -> Optional[float]:
        """Peso de `Value` después del cambio (el que se enseña en el aviso)."""
        return self.after.value_pct if self.after else None


KIND_ORDER = {"opened": 0, "increased": 1, "reduced": 2, "closed": 3}


@dataclass(frozen=True)
class Adjustment:
    """Un ajuste proporcional de la cartera, no una operación.

    eVaca (o una retirada o un ingreso de efectivo, o un rebalanceo) a veces
    cambia TODAS las posiciones en el mismo factor: por ejemplo, un 0,30% en las
    143 posiciones a la vez. Eso no son 143 ventas (ni 143 compras): es un solo
    ajuste. Se detecta porque muchas posiciones cambian con el mismo factor
    (ver `diff.split_adjustment`), y se resume en una línea o no se avisa.

    Vale en las dos direcciones: una bajada (recorte/retirada) o una subida
    (ingreso/normalización). El 05/11/2026 una subida proporcional en dos
    carteras se coló como 35 "COMPRA PARCIAL" falsas.

    `factor` es el multiplicador (0,997 = bajar un 0,30%; 1,009 = subir un 0,9%).
    `positions` es cuántos elementos entraron en el ajuste (activos, desde que se
    compara el total de cada uno).
    """

    factor: float
    positions: int

    @property
    def percentage(self) -> float:
        """La variación en %, sin signo, para el mensaje (0,30)."""
        return abs(1.0 - self.factor) * 100.0
