"""Tests de la lectura de la cartera: qué se guarda de cada posición.

Aquí está la pieza que hace posible distinguir una compra de una compra
parcial: de cada posición que publica eVaca se guarda su `PositionID` y sus
unidades. El orden de las claves no importa; el contenido sí.

Todo se prueba con un `session` falso: **ningún test toca la red**.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from evaca_monitor.client import EvacaClient  # noqa: E402
from evaca_monitor.models import Asset, EvacaUser, Instrument, Position  # noqa: E402
from evaca_monitor.monitor import Monitor  # noqa: E402
from evaca_monitor.state import State  # noqa: E402

USUARIO = {
    "username": "UsuarioEjemplo",
    "gcid": 1111111,
    "realCid": 2222222,
    "firstName": "Usuario",
    "lastName": "Ejemplo",
    "allowDisplayFullName": True,
}

CARTERA = {
    "AggregatedPositions": [
        {"InstrumentID": 1002, "Direction": "Buy", "Invested": 1.6, "Value": 1.6},
        {"InstrumentID": 6, "Direction": "Sell", "Invested": 0.71, "Value": 0.71},
    ]
}

# Dos operaciones vivas del mismo activo: el caso que antes se veía como un
# solo montón de unidades.
POSICIONES_1002 = {
    "PublicPositions": [
        {"PositionID": 701039100, "IsBuy": True, "Amount": 1.0},
        {"PositionID": 701039999, "IsBuy": True, "Amount": 0.6},
    ]
}

POSICIONES_6 = {
    "PublicPositions": [
        {"PositionID": 705000000, "IsBuy": False, "Amount": 0.354594},
        # Otra posición del mismo activo pero en largo: no debe contarse aquí.
        {"PositionID": 705000001, "IsBuy": True, "Amount": 9.0},
    ]
}


class FakeResponse:
    def __init__(self, body, *, status: int = 200, content_type: str = "application/json"):
        self.status_code = status
        self.text = body if isinstance(body, str) else json.dumps(body)
        self.headers = {"content-type": content_type}

    def json(self):
        return json.loads(self.text)


class FakeSession:
    """Devuelve la respuesta que toca según la ruta pedida.

    Por defecto usa la cartera y las posiciones de arriba; se pueden cambiar
    pasando `cartera` y/o `posiciones` (un diccionario activo -> lista).

    `cierres` es lo que contestará el histórico de cierres (lista de grupos tal
    cual la devuelve eVaca) y `historico_falla` permite simular que no contesta.

    `secuencias` sirve para simular una lectura vieja de un activo:
    `{instrumento: [[posiciones de la primera lectura], [posiciones de la
    segunda], ...]}`. Cada llamada gasta una; la última se repite.
    """

    def __init__(
        self,
        posiciones=None,
        cartera=None,
        cierres=None,
        historico_falla=None,
        secuencias=None,
    ):
        self.headers = {}
        self.llamadas: list[str] = []
        self.historico_llamadas = 0
        self.historico_params: list[dict] = []
        # (instrumento, ¿se pidió sin caché?) por cada lectura de posiciones.
        self.llamadas_posiciones: list[tuple[int, bool]] = []
        self.cartera = CARTERA if cartera is None else cartera
        self.cierres = cierres if cierres is not None else []
        self.historico_falla = historico_falla
        self.secuencias = {k: [list(v) for v in lista] for k, lista in (secuencias or {}).items()}
        self.posiciones = (
            {1002: POSICIONES_1002["PublicPositions"], 6: POSICIONES_6["PublicPositions"]}
            if posiciones is None
            else posiciones
        )

    def get(self, url, params=None, timeout=None, headers=None):
        self.llamadas.append(url)
        params = params or {}
        if "logininfo" in url:
            return FakeResponse(USUARIO)
        if "history/public" in url:
            self.historico_llamadas += 1
            self.historico_params.append(dict(params))
            if self.historico_falla == "caido":
                return FakeResponse({"error": "no"}, status=404)
            if self.historico_falla == "bloqueado":
                return FakeResponse("Just a moment...", content_type="text/html")
            return FakeResponse({"AggregatedInstrumentHistories": self.cierres})
        if "public/portfolios" in url:
            return FakeResponse(self.cartera)
        if "public/positions" in url:
            instrumento = int(params.get("instrumentId", 0))
            self.llamadas_posiciones.append((instrumento, "_" in params))
            if instrumento in self.secuencias:
                lecturas = self.secuencias[instrumento]
                return FakeResponse(
                    {"PublicPositions": lecturas.pop(0) if len(lecturas) > 1 else lecturas[0]}
                )
            return FakeResponse(
                {"PublicPositions": self.posiciones.get(instrumento, [])}
            )
        if "instrumentsmetadata" in url:
            return FakeResponse(
                {"InstrumentDisplayData": {"InstrumentDisplayName": "Activo"}}
            )
        raise AssertionError(f"petición inesperada: {url}")

    def close(self):
        pass


def test_en_los_largos_no_se_piden_posiciones(tmp_path):
    """Modo cartera: el total de un largo sale del `Invested` de la cartera.

    Una sola petición para toda la cartera (más el canario), en vez de una por
    activo.
    """
    client = EvacaClient(delay=0.0, session=FakeSession())
    monitor = Monitor(client, State(path=tmp_path / "state.json"), notify=lambda _t: None)

    snapshot = monitor.fetch_snapshot(monitor._resolve("UsuarioEjemplo"))

    largo = snapshot.assets["1002:Buy"]
    assert largo.positions == {}
    assert largo.units == 1.6, "las unidades son el Invested de la cartera"
    assert largo.invested_pct == 1.6
    assert largo.value_pct == 1.6


def test_el_aviso_lleva_el_usuario_de_la_watchlist_no_el_nombre_real(tmp_path):
    """05/11/2026: los avisos saludaban con el nombre real que publica el sitio.

    El nombre de referencia es el de la watchlist (el usuario que escribe el
    dueño del bot), aunque eVaca autorice mostrar el nombre completo.
    """
    avisos: list[str] = []
    state = State(path=tmp_path / "state.json")
    client = EvacaClient(delay=0.0, session=FakeSession())
    monitor = Monitor(client, state, notify=avisos.append)

    monitor.run(["usuarioejemplo"])  # línea base
    client.close()

    assert len(avisos) == 1
    assert "usuarioejemplo" in avisos[0]
    assert "Usuario Ejemplo" not in avisos[0], avisos[0]

    # Segunda pasada con una operación: cabecera 🔔 con el nombre de referencia.
    avisos.clear()
    cartera = {
        "AggregatedPositions": [
            {"InstrumentID": 1002, "Direction": "Buy", "Invested": 3.0, "Value": 3.0}
        ]
    }
    client = EvacaClient(delay=0.0, session=FakeSession(cartera=cartera))
    monitor = Monitor(client, state, notify=avisos.append)
    monitor.run(["usuarioejemplo"])
    client.close()

    assert len(avisos) == 1
    assert "🔔 <b>usuarioejemplo</b>" in avisos[0], avisos[0]
    assert "Usuario Ejemplo" not in avisos[0], avisos[0]


def test_las_posiciones_de_un_corto_si_se_leen(tmp_path):
    """En los cortos no está comprobado que Invested sea la suma: se leen."""
    client = EvacaClient(delay=0.0, session=FakeSession())
    monitor = Monitor(client, State(path=tmp_path / "state.json"), notify=lambda _t: None)

    snapshot = monitor.fetch_snapshot(monitor._resolve("UsuarioEjemplo"))

    corto = snapshot.assets["6:Sell"]
    assert set(corto.positions) == {705000000}
    assert corto.units == 0.354594
    assert corto.is_short is True


def test_dos_operaciones_iguales_del_mismo_activo_no_se_pisan(tmp_path):
    """Dos posiciones del mismo corto se suman; no se pisan."""
    dos_iguales = [
        {"PositionID": 705000000, "IsBuy": False, "Amount": 1.0},
        {"PositionID": 705000099, "IsBuy": False, "Amount": 1.0},
    ]
    cartera = {
        "AggregatedPositions": [
            {"InstrumentID": 6, "Direction": "Sell", "Invested": 2.0, "Value": 2.0}
        ]
    }
    client = EvacaClient(
        delay=0.0, session=FakeSession(cartera=cartera, posiciones={6: dos_iguales})
    )
    monitor = Monitor(client, State(path=tmp_path / "state.json"), notify=lambda _t: None)

    activo = monitor.fetch_snapshot(monitor._resolve("UsuarioEjemplo")).assets["6:Sell"]
    assert set(activo.positions) == {705000000, 705000099}
    assert activo.units == 2.0


# ---------------------------------------------------------------------- #
# Migración desde el estado antiguo
# ---------------------------------------------------------------------- #
def estado_antiguo(tmp_path, *, unidades_previas: float, unidades_ahora: float):
    """Un estado del formato viejo (solo unidades) y una cartera de ahora.

    El corte de `unidades_previas` a `unidades_ahora` es el caso peligroso:
    con solo mirar el total parece una venta, aunque en realidad se haya
    cerrado una operación y abierto otra.
    """
    ruta = tmp_path / "state.json"
    ruta.write_text(
        json.dumps(
            {
                "version": 2,
                "instruments": {},
                "users": {
                    "usuarioejemplo": {
                        "username": "UsuarioEjemplo",
                        "slug": "usuarioejemplo",
                        "gcid": 1111111,
                        "real_cid": 2222222,
                        "baseline_sent": True,
                        "assets": {
                            "1002:Buy": {
                                "instrument_id": 1002,
                                "direction": "Buy",
                                "units": unidades_previas,
                                "invested_pct": 10.0,
                            }
                        },
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    cartera = [
        {
            "InstrumentID": 1002,
            "Direction": "Buy",
            "Invested": unidades_ahora,
            "Value": unidades_ahora,
        }
    ]
    posiciones = {
        1002: [{"PositionID": 701039100, "IsBuy": True, "Amount": unidades_ahora}]
    }
    avisos: list[str] = []
    state = State.load(ruta)
    client = EvacaClient(
        delay=0.0,
        session=FakeSession(
            cartera={"AggregatedPositions": cartera}, posiciones=posiciones
        ),
    )
    monitor = Monitor(client, state, notify=avisos.append)
    monitor.run(["UsuarioEjemplo"])
    client.close()
    return state, avisos


def test_un_estado_antiguo_no_dispara_avisos_equivocados(tmp_path):
    """Con el estado viejo, la primera pasada solo vuelve a tomar la foto.

    Así no se avisa con datos que no puede comparar, y a partir de la siguiente
    ya compara totales.
    """
    state, avisos = estado_antiguo(tmp_path, unidades_previas=1.0, unidades_ahora=0.4)

    assert avisos == [], "no debe avisar con datos que no puede comparar"
    assert state.user("usuarioejemplo").needs_positions_baseline is False
    assert state.user("usuarioejemplo").assets["1002:Buy"].units == 0.4


def test_tras_migrar_el_estado_ya_compara_posiciones(tmp_path):
    """Y la foto nueva sirve: el cambio siguiente sí se avisa."""
    state, _ = estado_antiguo(tmp_path, unidades_previas=1.0, unidades_ahora=0.4)

    escenario = {
        "cartera": [
            {"InstrumentID": 1002, "Direction": "Buy", "Invested": 1.5, "Value": 1.5}
        ],
        "posiciones": {
            1002: [
                {"PositionID": 701039100, "IsBuy": True, "Amount": 0.4},
                {"PositionID": 701039999, "IsBuy": True, "Amount": 1.1},
            ]
        },
    }
    avisos: list[str] = []
    client = EvacaClient(
        delay=0.0,
        session=FakeSession(
            cartera={"AggregatedPositions": escenario["cartera"]},
            posiciones=escenario["posiciones"],
        ),
    )
    monitor = Monitor(client, state, notify=avisos.append)
    monitor.run(["UsuarioEjemplo"])
    client.close()

    assert len(avisos) == 1
    assert "COMPRA PARCIAL" in avisos[0]


# ---------------------------------------------------------------------- #
# Nombre del activo: no quedarse con "Instrumento 8804"
# ---------------------------------------------------------------------- #
class ClienteDeMetadatos:
    """Solo responde a get_instrument, que es lo único que usa este test."""

    def __init__(self, respuesta: dict | None):
        self.respuesta = respuesta
        self.llamadas = 0

    def get_instrument(self, instrument_id):
        self.llamadas += 1
        return self.respuesta


def test_sin_nombre_no_se_cachea_el_relleno(tmp_path):
    """Si el catálogo no da nombre, no se guarda "Instrumento 8804" para siempre."""
    state = State(path=tmp_path / "state.json")
    monitor = Monitor(ClienteDeMetadatos({}), state, notify=lambda _t: None)

    monitor._ensure_instrument(8804)
    assert 8804 not in state.instruments, "se cacheó un nombre de relleno"

    # La pasada siguiente ya trae el nombre: se guarda bien.
    monitor = Monitor(
        ClienteDeMetadatos(
            {"InstrumentDisplayName": "Sandisk Corp/DE", "SymbolFull": "SNDK"}
        ),
        state,
        notify=lambda _t: None,
    )
    monitor._ensure_instrument(8804)
    assert state.instruments[8804].label == "Sandisk Corp/DE (SNDK)"


def test_un_nombre_de_relleno_ya_cacheado_se_reintenta(tmp_path):
    """Regresión: un estado viejo pudo guardar "Instrumento 8804" como nombre."""
    state = State(path=tmp_path / "state.json")
    state.instruments[8804] = Instrument(8804, "Instrumento 8804", "")

    monitor = Monitor(
        ClienteDeMetadatos(
            {"InstrumentDisplayName": "Sandisk Corp/DE", "SymbolFull": "SNDK"}
        ),
        state,
        notify=lambda _t: None,
    )
    monitor._ensure_instrument(8804)
    assert state.instruments[8804].label == "Sandisk Corp/DE (SNDK)"


def test_un_activo_que_desaparece_se_avisa_con_su_nombre(tmp_path):
    """21/10/2026: se vendió Berkshire entera y el aviso decía "Instrumento 1118".

    Un activo que se vende entero ya no está en la foto, así que su nombre solo
    puede venir de la caché. Si falta (o es el relleno de un estado viejo), se
    pide al catálogo antes de redactar el aviso.
    """
    state = State(path=tmp_path / "state.json")
    avisos: list[str] = []
    _pasada_arbitro(state, avisos, UNA)  # línea base: cachea los cinco nombres
    avisos.clear()

    vendido = ACTIVOS_ARBITRO[-1]
    state.instruments.pop(vendido, None)  # simula el estado al que le faltaba

    cartera, posiciones = _cartera_de(
        {iid: UNA[iid] for iid in ACTIVOS_ARBITRO[:-1]}
    )
    session = FakeSession(cartera=cartera, posiciones=posiciones)
    client = EvacaClient(delay=0.0, session=session)
    reporte = Monitor(client, state, notify=avisos.append).run(["UsuarioEjemplo"])[0]
    client.close()

    assert [c.kind for c in reporte.changes] == ["closed"]
    assert "Activo" in avisos[0]
    assert "Instrumento" not in avisos[0], avisos[0]
    assert any(url.endswith(f"/{vendido}") for url in session.llamadas)
    assert state.instrument_label(vendido) == "Activo"


def test_si_el_nombre_del_que_desaparece_ya_esta_no_se_pide(tmp_path):
    """Y si ya estaba cacheado, no se gasta ninguna petición de más."""
    state = State(path=tmp_path / "state.json")
    avisos: list[str] = []
    _pasada_arbitro(state, avisos, UNA)
    avisos.clear()

    vendido = ACTIVOS_ARBITRO[-1]
    cartera, posiciones = _cartera_de(
        {iid: UNA[iid] for iid in ACTIVOS_ARBITRO[:-1]}
    )
    session = FakeSession(cartera=cartera, posiciones=posiciones)
    client = EvacaClient(delay=0.0, session=session)
    Monitor(client, state, notify=avisos.append).run(["UsuarioEjemplo"])
    client.close()

    assert not any(url.endswith(f"/{vendido}") for url in session.llamadas)
    assert "Instrumento" not in avisos[0]


# ---------------------------------------------------------------------- #
# Ajustes proporcionales de punta a punta
# ---------------------------------------------------------------------- #
def _cartera_con(factor: float = 1.0, *, compra_nueva: bool = False):
    """Seis instrumentos con una posición cada uno, todas al mismo factor.

    En el modo cartera el total de un largo es su `Invested`, así que la compra
    nueva también suma ahí (no en una posición suelta). La compra nueva suma dos
    puntos para que, aun con el ajuste, pase el umbral de aviso (1 punto).
    """
    cartera = []
    posiciones = {}
    for iid in (1002, 1003, 1004, 1005, 1006, 1007):
        invertido = factor + (2.0 if compra_nueva and iid == 1002 else 0.0)
        cartera.append(
            {
                "InstrumentID": iid,
                "Direction": "Buy",
                "Invested": invertido,
                "Value": invertido,
            }
        )
        posiciones[iid] = [{"PositionID": iid * 10, "IsBuy": True, "Amount": invertido}]
    return {"AggregatedPositions": cartera}, posiciones


def _pasada(
    state: State, avisos: list[str], factor: float, *, compra_nueva: bool = False
):
    cartera, posiciones = _cartera_con(factor, compra_nueva=compra_nueva)
    client = EvacaClient(
        delay=0.0,
        session=FakeSession(cartera=cartera, posiciones=posiciones),
    )
    reportes = Monitor(client, state, notify=avisos.append).run(["UsuarioEjemplo"])
    client.close()
    return reportes[0]


def test_un_ajuste_proporcional_solo_no_se_avisa(tmp_path):
    """Solo un ajuste del 0,30%: no hay nada que contar, no se manda mensaje."""
    state = State(path=tmp_path / "state.json")
    avisos: list[str] = []
    _pasada(state, avisos, 1.0)  # línea base
    avisos.clear()

    reporte = _pasada(state, avisos, 0.997)

    assert avisos == []
    assert reporte.adjustment is not None
    assert reporte.adjustment.positions == 6
    assert abs(reporte.adjustment.percentage - 0.3) < 1e-9


def test_un_ajuste_del_0_05_solo_tampoco_se_avisa(tmp_path):
    """El recorte del 20/10/2026: 0,05% en todas las posiciones.

    Salían 10 "ventas parciales" de 0,01 puntos de peso. No hay nada que
    contar: es un ajuste, no una operación.
    """
    state = State(path=tmp_path / "state.json")
    avisos: list[str] = []
    _pasada(state, avisos, 1.0)  # línea base
    avisos.clear()

    reporte = _pasada(state, avisos, 0.9995)

    assert avisos == []
    assert reporte.adjustment is not None
    assert reporte.adjustment.positions == 6
    assert abs(reporte.adjustment.percentage - 0.05) < 1e-9


def test_un_ajuste_con_una_compra_real_avisa_solo_la_compra(tmp_path):
    """El ajuste no se menciona; la compra real se avisa."""
    state = State(path=tmp_path / "state.json")
    avisos: list[str] = []
    _pasada(state, avisos, 1.0)  # línea base
    avisos.clear()

    reporte = _pasada(state, avisos, 0.997, compra_nueva=True)

    assert len(avisos) == 1
    assert "COMPRA PARCIAL" in avisos[0]
    assert "Reducción proporcional" not in avisos[0]
    assert len(reporte.changes) == 1


# ---------------------------------------------------------------------- #
# El histórico de cierres como árbitro
# ---------------------------------------------------------------------- #
# Cinco activos con una posición cada uno. Cada pasada les pone las unidades
# que diga `unidades`, así se puede simular un recorte DESIGUAL (el que el
# detector de ajustes no puede cazar) sin tocar el caso del ajuste uniforme.
ACTIVOS_ARBITRO = (1002, 1003, 1004, 1005, 1006)
# Estas pruebas del árbitro usan a propósito un umbral de aviso de 0,5 puntos:
# con el actual de 1 punto, una bajada que llegue al umbral ya es >=1% del
# activo y el histórico no puede descartarla. Con 0,5, un activo que pese más
# de la mitad de la cartera puede llegar al umbral y seguir siendo "pequeño".
UNA = {1002: 60.0, 1003: 10.0, 1004: 10.0, 1005: 10.0, 1006: 10.0}
# Del 0,1% al 0,9%: cada activo una cosa distinta, así que no hay ajuste. Solo
# 1002 mueve 0,54 puntos; el resto se queda por debajo del umbral de 0,5 de
# estas pruebas.
RECORTE_DESIGUAL = {1002: 59.46, 1003: 9.99, 1004: 9.97, 1005: 9.95, 1006: 9.93}


def _cartera_de(unidades):
    """Cartera con una posición por cada activo de `unidades`."""
    cartera = []
    posiciones = {}
    for iid, cantidad in unidades.items():
        cartera.append(
            {
                "InstrumentID": iid,
                "Direction": "Buy",
                "Invested": cantidad,
                "Value": cantidad,
            }
        )
        posiciones[iid] = [{"PositionID": iid * 10, "IsBuy": True, "Amount": cantidad}]
    return {"AggregatedPositions": cartera}, posiciones


def _cartera_arbitro(unidades):
    return _cartera_de({iid: unidades[iid] for iid in ACTIVOS_ARBITRO})


def _pasada_arbitro(
    state, avisos, unidades, *, cierres=None, falla=None, umbral: float = 1.0
):
    cartera, posiciones = _cartera_arbitro(unidades)
    session = FakeSession(
        cartera=cartera,
        posiciones=posiciones,
        cierres=cierres,
        historico_falla=falla,
    )
    client = EvacaClient(delay=0.0, session=session)
    reporte = Monitor(
        client, state, notify=avisos.append, min_change_pct=umbral
    ).run(["UsuarioEjemplo"])[0]
    client.close()
    return reporte, session


def test_un_recorte_desigual_lo_resuelve_el_historico(tmp_path):
    """Lo que el detector de ajustes no puede cazar lo caza el histórico.

    Cinco recortes de tamaños distintos (0,1% ... 0,9%): la heurística no puede
    llamarlo ajuste. Con el umbral de 0,5 configurado en esta prueba, los cuatro
    pequeños no llegan; el de 1002 (0,54 puntos y 0,9% de su posición) sí llega,
    y el histórico dice que no ha cerrado nada, así que no es una venta.
    """
    state = State(path=tmp_path / "state.json")
    avisos: list[str] = []
    _pasada_arbitro(state, avisos, UNA)  # línea base
    avisos.clear()

    reporte, session = _pasada_arbitro(
        state, avisos, RECORTE_DESIGUAL, umbral=0.5
    )

    assert session.historico_llamadas == 1, "el histórico se pide una sola vez"
    assert reporte.closes == {}
    assert reporte.changes == []
    assert avisos == []
    assert reporte.adjustment is None


def test_si_el_historico_no_contesta_se_decide_como_antes(tmp_path):
    """El histórico no puede tumbar una pasada: con el umbral de 0,5 de esta
    prueba, la bajada que llega al umbral se avisa y el resto se queda fuera."""
    state = State(path=tmp_path / "state.json")
    avisos: list[str] = []
    _pasada_arbitro(state, avisos, UNA)
    avisos.clear()

    reporte, session = _pasada_arbitro(
        state, avisos, RECORTE_DESIGUAL, falla="caido", umbral=0.5
    )

    assert session.historico_llamadas == 1
    assert reporte.closes is None
    assert len(reporte.changes) == 1, "con 0,5 de umbral, solo 1002 lo supera"
    assert len(avisos) == 1
    assert "VENTA PARCIAL" in avisos[0]


def test_si_el_historico_esta_bloqueado_tampoco_rompe_la_pasada(tmp_path):
    state = State(path=tmp_path / "state.json")
    avisos: list[str] = []
    _pasada_arbitro(state, avisos, UNA)
    avisos.clear()

    reporte, session = _pasada_arbitro(
        state, avisos, RECORTE_DESIGUAL, falla="bloqueado", umbral=0.5
    )

    assert session.historico_llamadas == 1
    assert reporte.closes is None
    assert len(avisos) == 1


def test_un_cierre_en_el_historico_respalda_la_bajada(tmp_path):
    """Si el histórico dice que ese activo ha cerrado algo, la bajada es venta."""
    state = State(path=tmp_path / "state.json")
    avisos: list[str] = []
    _pasada_arbitro(state, avisos, UNA)
    avisos.clear()

    reporte, session = _pasada_arbitro(
        state,
        avisos,
        RECORTE_DESIGUAL,
        cierres=[{"InstrumentID": 1002, "TotalNumberOfPositions": 1}],
        umbral=0.5,
    )

    assert reporte.closes == {1002: 1}
    assert [c.instrument_id for c in reporte.changes] == [1002]
    assert len(avisos) == 1


def test_una_pasada_de_compras_no_pide_el_historico(tmp_path):
    """Si no hay ninguna bajada pequeña, el histórico no hace falta.

    Ahorra una petición por persona y pasada: solo se pide cuando hay una
    bajada que el árbitro podría descartar.
    """
    state = State(path=tmp_path / "state.json")
    avisos: list[str] = []
    _pasada_arbitro(state, avisos, UNA)
    avisos.clear()

    reporte, session = _pasada_arbitro(
        state, avisos, {**UNA, 1002: 62.0}, cierres=[]
    )

    assert session.historico_llamadas == 0
    assert reporte.closes is None
    assert len(reporte.changes) == 1
    assert "COMPRA PARCIAL" in avisos[0]


def test_el_cid_guardado_evita_resolver_otra_vez(tmp_path):
    """El CID no cambia entre pasadas: no se vuelve a pedir logininfo."""
    state = State(path=tmp_path / "state.json")
    avisos: list[str] = []
    _pasada_arbitro(state, avisos, UNA)  # línea base: resuelve y guarda el CID

    cartera, posiciones = _cartera_arbitro(UNA)
    session = FakeSession(cartera=cartera, posiciones=posiciones)
    client = EvacaClient(delay=0.0, session=session)
    Monitor(client, state, notify=avisos.append).run(["UsuarioEjemplo"])
    client.close()

    assert not any("logininfo" in url for url in session.llamadas)
    assert any("public/portfolios" in url for url in session.llamadas)


class _SessionQueYaNoConoceElCid(FakeSession):
    """La primera cartera con el CID guardado da 404; el resuelto funciona."""

    def get(self, url, params=None, timeout=None, headers=None):
        if "public/portfolios" in url and (params or {}).get("cid") != 2222222:
            self.llamadas.append(url)
            return FakeResponse({"error": "no existe"}, status=404)
        return super().get(url, params, timeout, headers)


def test_si_el_cid_guardado_no_vale_se_resuelve_y_se_reintenta(tmp_path):
    state = State(path=tmp_path / "state.json")
    anterior = state.upsert_user(
        EvacaUser(username="UsuarioEjemplo", gcid=1111111, real_cid=9999999)
    )
    anterior.baseline_sent = True
    anterior.assets = {}
    session = _SessionQueYaNoConoceElCid()
    client = EvacaClient(delay=0.0, session=session)
    avisos: list[str] = []

    Monitor(client, state, notify=avisos.append).run(["UsuarioEjemplo"])
    client.close()

    assert any("logininfo" in url for url in session.llamadas)
    assert state.user("UsuarioEjemplo").user.real_cid == 2222222


# ---------------------------------------------------------------------- #
# Compras de redondeo: no se avisan, pero la foto se guarda
# ---------------------------------------------------------------------- #
# Cinco activos al 11%: un peso normal, no de mentira.
GRANDE = {iid: 11.0 for iid in ACTIVOS_ARBITRO}


def test_una_compra_de_milesimas_no_manda_mensaje(tmp_path):
    """26/10/2026: llegaba "COMPRA PARCIAL" con el mismo porcentaje.

    eVaca publica el `Invested` redondeado y un activo sube milésimas sin que
    nadie compre: no hay nada que copiar y el mensaje diría "11,00% → 11,00%".
    """
    state = State(path=tmp_path / "state.json")
    avisos: list[str] = []
    _pasada_arbitro(state, avisos, GRANDE)  # línea base
    avisos.clear()

    reporte, _ = _pasada_arbitro(state, avisos, {**GRANDE, 1002: 11.0003})

    assert reporte.changes == []
    assert avisos == []
    # La foto nueva SÍ se guarda: el aviso no se repite en la pasada siguiente.
    assert state.user("usuarioejemplo").assets["1002:Buy"].units == 11.0003


def test_una_compra_que_se_ve_si_manda_mensaje(tmp_path):
    """La misma cartera, con una compra de verdad: se avisa antes y ahora."""
    state = State(path=tmp_path / "state.json")
    avisos: list[str] = []
    _pasada_arbitro(state, avisos, GRANDE)
    avisos.clear()

    reporte, _ = _pasada_arbitro(state, avisos, {**GRANDE, 1002: 12.0})

    assert len(reporte.changes) == 1
    assert len(avisos) == 1
    assert "COMPRA PARCIAL" in avisos[0]
    assert "11,00% → 12,00%" in avisos[0]


def _pasada_explicita(state, avisos, cartera):
    """Pasada con una cartera literal, para fijar `Invested` y `Value` a mano."""
    posiciones = {
        fila["InstrumentID"]: [
            {
                "PositionID": fila["InstrumentID"] * 10,
                "IsBuy": True,
                "Amount": fila["Invested"],
            }
        ]
        for fila in cartera["AggregatedPositions"]
    }
    client = EvacaClient(
        delay=0.0, session=FakeSession(cartera=cartera, posiciones=posiciones)
    )
    reporte = Monitor(client, state, notify=avisos.append).run(["UsuarioEjemplo"])[0]
    client.close()
    return reporte


def test_el_aviso_del_monitor_usa_el_peso_de_value(tmp_path):
    """El porcentaje del aviso sale de `Value`; la detección sigue con unidades."""
    state = State(path=tmp_path / "state.json")
    avisos: list[str] = []
    antes = {
        "AggregatedPositions": [
            {"InstrumentID": 1002, "Direction": "Buy", "Invested": 5.97, "Value": 6.50}
        ]
    }
    despues = {
        "AggregatedPositions": [
            {"InstrumentID": 1002, "Direction": "Buy", "Invested": 3.35, "Value": 3.20}
        ]
    }
    _pasada_explicita(state, avisos, antes)  # línea base
    avisos.clear()

    reporte = _pasada_explicita(state, avisos, despues)

    assert [c.kind for c in reporte.changes] == ["reduced"]
    assert len(avisos) == 1
    assert "VENTA PARCIAL" in avisos[0]
    assert "6,50% → 3,20%" in avisos[0]
    assert "5,97%" not in avisos[0]
    assert "3,35%" not in avisos[0]
    guardado = state.user("usuarioejemplo").assets["1002:Buy"]
    assert guardado.invested_pct == 3.35
    assert guardado.value_pct == 3.20


def test_si_solo_se_mueve_el_mercado_no_avisa(tmp_path):
    """Subir `Value` sin mover `Invested` no es una operación: no hay aviso."""
    state = State(path=tmp_path / "state.json")
    avisos: list[str] = []
    antes = {
        "AggregatedPositions": [
            {"InstrumentID": 1002, "Direction": "Buy", "Invested": 5.0, "Value": 5.0}
        ]
    }
    despues = {
        "AggregatedPositions": [
            {"InstrumentID": 1002, "Direction": "Buy", "Invested": 5.0, "Value": 6.5}
        ]
    }
    _pasada_explicita(state, avisos, antes)
    avisos.clear()

    reporte = _pasada_explicita(state, avisos, despues)

    assert reporte.changes == []
    assert avisos == []
    assert state.user("usuarioejemplo").assets["1002:Buy"].value_pct == 6.5


def test_una_subida_proporcional_de_toda_la_cartera_no_avisa(tmp_path):
    """05/11/2026: eVaca subió todas las unidades en el mismo factor.

    Dos carteras seguidas recibieron "COMPRA PARCIAL" en todos sus activos, con
    subidas de ~0,9% y ~2,4%. No eran compras: es el ajuste proporcional, pero
    hacia arriba. Ahora se trata igual que el de bajada y no se avisa.
    """
    state = State(path=tmp_path / "state.json")
    avisos: list[str] = []
    _pasada_arbitro(state, avisos, GRANDE)  # línea base
    avisos.clear()

    subida = {iid: unidades * 1.009 for iid, unidades in GRANDE.items()}
    reporte, _ = _pasada_arbitro(state, avisos, subida)

    assert reporte.changes == []
    assert reporte.adjustment is not None
    assert abs(reporte.adjustment.factor - 1.009) < 1e-9
    assert avisos == []
    # La foto nueva se guarda: el ajuste no se repite en la pasada siguiente.
    guardado = state.user("usuarioejemplo").assets["1002:Buy"].units
    assert abs(guardado - 11.099) < 1e-9


def test_una_compra_de_redondeo_no_estorba_a_una_compra_de_verdad(tmp_path):
    """Dos activos en la misma pasada: solo el aviso de la compra real."""
    state = State(path=tmp_path / "state.json")
    avisos: list[str] = []
    _pasada_arbitro(state, avisos, GRANDE)
    avisos.clear()

    reporte, _ = _pasada_arbitro(
        state, avisos, {**GRANDE, 1002: 11.0003, 1003: 12.0}
    )

    assert [c.instrument_id for c in reporte.changes] == [1003]
    assert len(avisos) == 1
    assert "11,00% → 12,00%" in avisos[0]


def _pasada_con(state, avisos, unidades, *, cierres=None):
    """Una pasada con los activos que diga `unidades` (id -> total invertido)."""
    cartera, posiciones = _cartera_de(unidades)
    session = FakeSession(cartera=cartera, posiciones=posiciones, cierres=cierres)
    client = EvacaClient(delay=0.0, session=session)
    reporte = Monitor(client, state, notify=avisos.append).run(["UsuarioEjemplo"])[0]
    client.close()
    return reporte, session


def test_el_ajuste_pequeno_se_ve_antes_que_los_cambios_de_redondeo(tmp_path):
    """07/12/2026: reajuste del 0,0066% en toda la cartera + una compra real.

    El reajuste movió todas las posiciones, pero solo las que estaban pegadas a
    un escalón de 0,01 (TLT 16,78% y ETOR 4,64%) cambiaban de decimal. Antes
    salían como COMPRA PARCIAL porque el filtro de cambios diminutos corría
    antes que el detector de ajustes y le quitaba la prueba. Ahora se detecta el
    ajuste y solo se avisa la compra de verdad (que pasa el umbral).
    """
    state = State(path=tmp_path / "state.json")
    avisos: list[str] = []
    antes = {1002: 16.784363, 1003: 4.644902, 1004: 0.29, 1005: 0.58, 1006: 11.0}
    _pasada_con(state, avisos, antes)  # línea base
    avisos.clear()

    factor = 1.0000655
    despues = {iid: unidades * factor for iid, unidades in antes.items()}
    despues[1004] = 1.5  # compra real (más que quintuplica la posición)
    reporte, _ = _pasada_con(state, avisos, despues, cierres=[])

    assert reporte.adjustment is not None
    assert reporte.adjustment.positions == 4
    assert [c.instrument_id for c in reporte.changes] == [1004]
    assert len(avisos) == 1
    assert "COMPRA PARCIAL" in avisos[0]
    assert "16,78%" not in avisos[0], avisos[0]


def test_el_ejemplo_con_activos_nuevos_y_compra_parcial_no_avisa(tmp_path):
    """Con el umbral de 1 punto no sale el aviso de NKE, VXX ni TMF.

    NKE entra con 0,29%, VXX con 0,35% y TMF sube de 4,71% a 5,45% (+0,74
    puntos): los tres cambios se quedan por debajo del umbral.
    """
    state = State(path=tmp_path / "state.json")
    avisos: list[str] = []
    _pasada_con(state, avisos, {1004: 4.71})  # línea base
    avisos.clear()

    reporte, _ = _pasada_con(
        state, avisos, {1002: 0.29, 1003: 0.35, 1004: 5.45}
    )

    assert reporte.changes == []
    assert reporte.adjustment is None
    assert avisos == []
    # La foto nueva se guarda: los activos nuevos no se vuelven a evaluar.
    guardados = state.user("usuarioejemplo").assets
    assert {"1002:Buy", "1003:Buy", "1004:Buy"} <= set(guardados)


def test_una_venta_total_solo_avisa_si_su_peso_llega_a_un_punto(tmp_path):
    """Vender del todo un 0,6% no avisa; vender del todo un 1,0%, sí."""
    state = State(path=tmp_path / "state.json")
    avisos: list[str] = []
    _pasada_con(state, avisos, {1002: 0.6, 1004: 1.0})  # línea base
    avisos.clear()

    reporte, _ = _pasada_con(state, avisos, {})

    assert [c.kind for c in reporte.changes] == ["closed"]
    assert [c.instrument_id for c in reporte.changes] == [1004]
    assert len(avisos) == 1
    assert "VENTA" in avisos[0]
    assert "1002:Buy" not in state.user("usuarioejemplo").assets
    assert "1004:Buy" not in state.user("usuarioejemplo").assets


def test_una_bajada_de_milesimas_no_se_avisa_ni_con_cierres(tmp_path):
    """0,02 puntos de bajada es ruido aunque el histórico diga que hubo un cierre."""
    state = State(path=tmp_path / "state.json")
    avisos: list[str] = []
    _pasada_arbitro(state, avisos, UNA)  # línea base
    avisos.clear()

    reporte, _ = _pasada_arbitro(
        state,
        avisos,
        {**UNA, 1002: 59.98},
        cierres=[{"InstrumentID": 1002, "TotalNumberOfPositions": 1}],
    )

    assert reporte.changes == []
    assert avisos == []


def test_la_marca_de_agua_se_guarda_y_es_la_que_se_usa(tmp_path):
    """El histórico se pide "desde la foto anterior", no desde el principio."""
    state = State(path=tmp_path / "state.json")
    avisos: list[str] = []
    _pasada_arbitro(state, avisos, UNA)  # línea base

    primero = state.user("usuarioejemplo").history_since
    assert primero is not None

    avisos.clear()
    _, session = _pasada_arbitro(
        state, avisos, RECORTE_DESIGUAL, umbral=0.5
    )

    assert session.historico_params[0]["startTime"] == primero
    segundo = state.user("usuarioejemplo").history_since
    assert segundo is not None and segundo >= primero


def test_un_estado_sin_marca_de_agua_no_se_calla_nada(tmp_path):
    """Estado de antes de este cambio: hay posiciones pero no marca de agua."""
    state = State(path=tmp_path / "state.json")
    avisos: list[str] = []
    _pasada_arbitro(state, avisos, UNA)
    state.user("usuarioejemplo").history_since = None  # como un estado viejo
    avisos.clear()

    reporte, session = _pasada_arbitro(
        state, avisos, RECORTE_DESIGUAL, umbral=0.5
    )

    assert session.historico_llamadas == 0
    assert len(reporte.changes) == 1
    assert len(avisos) == 1
    # Y se aprovecha para dejar puesta la marca de agua.
    assert state.user("usuarioejemplo").history_since is not None

# ---------------------------------------------------------------------- #
# Canario: en cada pasada se comprueba que Invested sigue siendo las unidades
# ---------------------------------------------------------------------- #
def _pasada_simple(state, avisos, unidades, *, posiciones=None):
    cartera, por_defecto = _cartera_de(unidades)
    session = FakeSession(cartera=cartera, posiciones=posiciones or por_defecto)
    client = EvacaClient(delay=0.0, session=session)
    reporte = Monitor(client, state, notify=avisos.append).run(["UsuarioEjemplo"])[0]
    client.close()
    return reporte, session


def test_en_cada_pasada_se_comprueba_un_activo(tmp_path, monkeypatch):
    """El canario pide las posiciones de UN largo (no de todos)."""
    monkeypatch.setattr("evaca_monitor.monitor.time.time", lambda: 0.0)
    state = State(path=tmp_path / "state.json")
    avisos: list[str] = []

    _, session = _pasada_simple(state, avisos, UNA)

    assert len(session.llamadas_posiciones) == 1, "solo el canario"
    instrumento, sin_cache = session.llamadas_posiciones[0]
    assert instrumento in ACTIVOS_ARBITRO
    assert sin_cache is False


def test_el_canario_avisa_si_no_cuadra(tmp_path, monkeypatch):
    """Si Invested deja de ser las unidades, queda un aviso en el log."""
    monkeypatch.setattr("evaca_monitor.monitor.time.time", lambda: 0.0)
    state = State(path=tmp_path / "state.json")
    avisos: list[str] = []

    # La cartera dice 1.0 pero las posiciones de ese activo suman 3.0.
    cartera, posiciones = _cartera_de(UNA)
    cartera["AggregatedPositions"][0]["Invested"] = 1.0
    malo = cartera["AggregatedPositions"][0]["InstrumentID"]
    posiciones[malo] = [{"PositionID": malo * 10, "IsBuy": True, "Amount": 3.0}]

    session_llamadas = []
    _, session = _pasada_simple(state, avisos, UNA, posiciones=posiciones)
    session_llamadas = session.llamadas_posiciones

    # Dos lecturas del activo: la normal y la de sin caché.
    assert [x for x in session_llamadas if x[0] == malo] == [(malo, False), (malo, True)]
    assert avisos, "la pasada sigue y avisa de la línea base"


def test_sin_largos_no_hay_canario(tmp_path):
    """Una cartera solo de cortos no gasta petición de canario."""
    state = State(path=tmp_path / "state.json")
    avisos: list[str] = []
    cartera = {
        "AggregatedPositions": [
            {"InstrumentID": 6, "Direction": "Sell", "Invested": 2.0, "Value": 2.0}
        ]
    }
    posiciones = {6: [{"PositionID": 60, "IsBuy": False, "Amount": 2.0}]}
    session = FakeSession(cartera=cartera, posiciones=posiciones)
    client = EvacaClient(delay=0.0, session=session)
    Monitor(client, state, notify=avisos.append).run(["UsuarioEjemplo"])
    client.close()

    assert session.llamadas_posiciones == [(6, False)], "solo la lectura del corto"


def test_el_canario_rota_entre_los_largos():
    from evaca_monitor.monitor import _activo_canario

    largo = Asset(1002, "Buy", {}, 1.0, total=1.0)
    otro = Asset(1003, "Buy", {}, 1.0, total=1.0)
    corto = Asset(6, "Sell", {60: Position(60, 1.0)}, 1.0)
    activos = {a.key: a for a in (largo, otro, corto)}

    vistos = {_activo_canario(activos, turno).instrument_id for turno in (0, 1)}
    assert vistos == {1002, 1003}
    assert _activo_canario({"6:Sell": corto}, 0) is None

def test_el_canario_se_hace_una_vez_por_pasada(tmp_path):
    """El contrato es global: con varias personas basta una comprobación."""
    state = State(path=tmp_path / "state.json")
    avisos: list[str] = []
    cartera, posiciones = _cartera_de(UNA)
    session = FakeSession(cartera=cartera, posiciones=posiciones)
    client = EvacaClient(delay=0.0, session=session)
    Monitor(client, state, notify=avisos.append).run(
        ["UsuarioEjemplo", "OtroUsuario"]
    )
    client.close()

    canarios = [
        instrumento
        for instrumento, sin_cache in session.llamadas_posiciones
        if instrumento == 1002 and not sin_cache
    ]
    assert canarios == [1002], "el canario se pidió más de una vez en la pasada"


def test_el_canario_va_mirando_todos_los_activos(tmp_path):
    """Pasada a pasada, el canario recorre todos los largos, uno por pasada.

    El turno va en el estado (no en la hora), así que da igual cada cuánto se
    ejecute: en N pasadas ha mirado los N activos.
    """
    state = State(path=tmp_path / "state.json")
    avisos: list[str] = []
    cartera, posiciones = _cartera_de(UNA)
    session = FakeSession(cartera=cartera, posiciones=posiciones)
    client = EvacaClient(delay=0.0, session=session)
    monitor = Monitor(client, state, notify=avisos.append)

    for _ in range(len(ACTIVOS_ARBITRO)):
        monitor.run(["UsuarioEjemplo"])
    client.close()

    vistos = [iid for iid, sin_cache in session.llamadas_posiciones if not sin_cache]
    assert sorted(vistos) == sorted(ACTIVOS_ARBITRO), "uno por pasada, sin repetir"
