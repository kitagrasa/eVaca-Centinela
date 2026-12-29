"""Estado persistente entre ejecuciones.

`state/state.json` guarda **solo lo imprescindible** para detectar operaciones:
por cada activo, sus posiciones abiertas (identificador y unidades), su
dirección (largo/corto) y sus pesos como contexto (`invested_pct` para el
umbral y `value_pct` para enseñar el de mercado). El identificador de cada
posición es lo que permite distinguir una compra nueva de una compra parcial.
No guarda fechas de las operaciones, ni precios, ni ganancias: solo
`history_since`, la marca de agua de hasta dónde se ha mirado el histórico de
cierres.

Hay tres ficheros, con papeles distintos:

* `state.json`   -> la memoria del monitor. Versionado: el workflow lo commitea.
* `cooldown.json`-> cuándo se avisó por última vez de cada problema. Versionado,
                    para que el "no repetir avisos" funcione de verdad en
                    GitHub Actions (donde cada ejecución empieza de cero).
* `*.runtime.json`-> datos volátiles de una ejecución. NO versionado.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Optional

from .models import Asset, EvacaUser, Instrument

STATE_VERSION = 3
COOLDOWN_FILE = "cooldown.json"

log = logging.getLogger(__name__)


class StateCorruptError(RuntimeError):
    """El fichero de estado no se puede leer.

    Se deja intacto a propósito: quien lo edite a mano puede repararlo, y
    regenerarlo desde cero dispararía avisos falsos de "lo ha vendido todo".
    """

    def __init__(self, path: Path, causa: Exception) -> None:
        self.path = path
        self.causa = causa
        super().__init__(f"El fichero de estado {path} está dañado: {causa}")


@dataclass
class UserState:
    """La memoria de un usuario: sus activos y si ya se le mandó la línea base.

    No se guarda nada más. En particular, no hay lista de "instrumentos
    conocidos": se tuvo una vez y era peso muerto que crecía sin límite y no
    se leía en ningún sitio.
    """

    user: EvacaUser
    assets: dict[str, Asset] = field(default_factory=dict)
    baseline_sent: bool = False
    # El estado venía del formato antiguo, que guardaba unidades totales sin
    # decir de qué posiciones venían. No se puede comparar con precisión, así
    # que la primera pasada solo vuelve a tomar la foto.
    needs_positions_baseline: bool = False
    # Instante (UTC, ISO) de la foto anterior: hasta ahí se han mirado los
    # cierres en el histórico. Sirve para preguntar solo por lo nuevo en vez de
    # releer meses de operaciones. Si falta (estado viejo), la pasada se
    # resuelve sin histórico, como siempre.
    history_since: Optional[str] = None
    # Turno del canario: qué activo se comprueba en la próxima pasada. Avanza de
    # uno en uno, así que en N pasadas ha mirado los N activos.
    canario: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "username": self.user.username,
            "slug": self.user.slug,
            "gcid": self.user.gcid,
            "real_cid": self.user.real_cid,
            "demo_cid": self.user.demo_cid,
            "baseline_sent": self.baseline_sent,
            "needs_positions_baseline": self.needs_positions_baseline,
            "history_since": self.history_since,
            "canario": self.canario,
            "assets": {key: asset.to_dict() for key, asset in sorted(self.assets.items())},
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any], *, version: int = STATE_VERSION) -> "UserState":
        # `display_name` y `allow_display_full_name` (y los nombres reales de la
        # API) ya no se guardan: el nombre de los avisos es el de la watchlist.
        # Los estados viejos que aún los traigan los ignoran y desaparecen al
        # guardar, igual que pasó con el avatar.
        user = EvacaUser(
            username=data["username"],
            gcid=int(data["gcid"]),
            real_cid=int(data["real_cid"]),
            demo_cid=data.get("demo_cid"),
        )
        raw_assets = data.get("assets") or {}
        assets = {
            str(key): Asset.from_dict(payload) for key, payload in raw_assets.items()
        }
        # Los estados anteriores al 3 guardaban solo el total de unidades: al
        # no saber de qué posiciones venía, cualquier comparación daría avisos
        # equivocados (una venta parcial se anunciaría como venta total).
        #
        # Lo decide la VERSIÓN, no el campo guardado: si el fichero está en la
        # versión actual, sus datos ya son buenos aunque el campo diga True
        # (pasa justo al guardar un estado migrado, antes de procesarlo).
        heredado = version < STATE_VERSION
        return cls(
            user=user,
            assets=assets,
            baseline_sent=bool(data.get("baseline_sent")),
            needs_positions_baseline=heredado,
            history_since=data.get("history_since") or None,
            canario=int(data.get("canario") or 0),
        )


@dataclass
class State:
    path: Path
    instruments: dict[int, Instrument] = field(default_factory=dict)
    users: dict[str, UserState] = field(default_factory=dict)
    version: int = STATE_VERSION

    # -------------------------------------------------------------- #
    @classmethod
    def load(cls, path: str | os.PathLike[str]) -> "State":
        state_path = Path(path)
        if not state_path.exists():
            return cls(path=state_path)

        raw_text = state_path.read_text(encoding="utf-8").strip()
        if not raw_text:
            return cls(path=state_path)
        try:
            raw = json.loads(raw_text)
        except ValueError as exc:
            raise StateCorruptError(state_path, exc) from exc
        if not isinstance(raw, dict):
            raise StateCorruptError(
                state_path, ValueError("el contenido no es un objeto JSON")
            )

        version = int(raw.get("version", STATE_VERSION))
        instruments = {
            int(iid): Instrument.from_dict(payload)
            for iid, payload in (raw.get("instruments") or {}).items()
        }
        users = {
            name: UserState.from_dict(payload, version=version)
            for name, payload in (raw.get("users") or {}).items()
        }
        return cls(
            path=state_path,
            instruments=instruments,
            users=users,
            version=version,
        )

    # -------------------------------------------------------------- #
    def user(self, username: str) -> Optional[UserState]:
        """Busca el estado de un usuario por su nombre, sin distinguir mayúsculas."""
        key = username.lower()
        if key in self.users:
            return self.users[key]
        for name, user_state in self.users.items():
            if name.lower() == key:
                return user_state
        return None

    def upsert_user(self, user: EvacaUser) -> UserState:
        """Crea o actualiza el estado de un usuario.

        La clave es siempre el nombre en minúsculas, de modo que si en
        watchlist.md escribes "UsuarioEjemplo" en vez de "usuarioejemplo" no
        se pierde la memoria acumulada ni recibes una línea base de más.
        """
        key = user.slug
        existing = self.user(user.username)
        if existing is None:
            existing = UserState(user=user)
            self.users[key] = existing
        elif key not in self.users:
            self.users.pop(existing.user.username, None)
            self.users[key] = existing
        existing.user = user
        return existing

    def prune_users(self, keep: Iterable[str]) -> list[str]:
        """Olvida a los usuarios que ya no están en la lista de seguimiento.

        Así no se acumulan datos de gente a la que has dejado de seguir, y al
        volver a añadirla empieza limpia (con su línea base) en vez de avisarte
        de todas las operaciones que hizo mientras no la mirabas.
        """
        wanted = {name.lower() for name in keep}
        sobrantes = [
            name
            for name in self.users
            if name.lower() not in wanted
        ]
        for name in sobrantes:
            del self.users[name]
        return sobrantes

    def instrument_label(self, instrument_id: int) -> str:
        instrument = self.instruments.get(instrument_id)
        if instrument is None:
            return f"Instrumento {instrument_id}"
        return instrument.label

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "instruments": {
                str(iid): inst.to_dict() for iid, inst in sorted(self.instruments.items())
            },
            "users": {
                name: user_state.to_dict() for name, user_state in sorted(self.users.items())
            },
        }

    def save(self) -> bool:
        """Guarda el estado. Devuelve True si el contenido ha cambiado.

        IMPORTANTE: al guardar se migra el fichero a `STATE_VERSION`.

        Antes se escribía `self.version`, que era la versión que traía el
        fichero leído. Si el estado era de la versión 2, se guardaba otra vez
        como "version": 2 y TODAS las pasadas siguientes volvían a considerarlo
        antiguo (`needs_positions_baseline = True`): el monitor se pasaba la
        vida "aprendiendo" posiciones y **nunca avisaba de ninguna operación**.
        Con un estado v2 eso es exactamente lo que pasaba, sin ningún error
        visible: las ejecuciones salían en verde.
        """
        self.version = STATE_VERSION
        return _write_if_changed(
            self.path,
            json.dumps(self.to_dict(), indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        )


class RuntimeState:
    """Datos volátiles que no queremos versionar (evita commits innecesarios)."""

    def __init__(self, path: str | os.PathLike[str]) -> None:
        self.path = Path(path)
        self.data: dict[str, Any] = {}
        if self.path.exists():
            try:
                self.data = json.loads(self.path.read_text(encoding="utf-8"))
            except (ValueError, OSError):
                self.data = {}

    def get(self, key: str, default: Any = None) -> Any:
        return self.data.get(key, default)

    def set(self, key: str, value: Any) -> None:
        self.data[key] = value

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(
            json.dumps(self.data, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )


def cooldown_path(state_path: str | os.PathLike[str]) -> Path:
    """Dónde vive cooldown.json, junto al fichero de estado."""
    return Path(state_path).parent / COOLDOWN_FILE


def _write_if_changed(path: Path, payload: str) -> bool:
    if path.exists():
        try:
            if path.read_text(encoding="utf-8") == payload:
                return False
        except OSError:
            pass
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", dir=path.parent, delete=False
    ) as handle:
        handle.write(payload)
        tmp_name = handle.name
    os.replace(tmp_name, path)
    return True
