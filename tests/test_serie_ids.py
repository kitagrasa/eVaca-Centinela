"""Tests de la identidad con pista y del mapa privado de ids.

Aquí se comprueba lo que hace privado el repositorio del código: los ids son
estables, llevan solo 2 caracteres del usuario, el mapa mantiene solo a los
traders activos y nunca se escribe dentro del repositorio público.
"""

from __future__ import annotations

import hashlib
import logging
import re
from pathlib import Path

from evaca_monitor import serie_run, serie_store
from evaca_monitor.config import Config, SeriesConfig
from evaca_monitor.serie import pista_id, serie_id, serie_id_heredado
from evaca_monitor.serie_run import (
    RAIZ_CODIGO,
    RunConfig,
    SerieRun,
    en_github_actions,
)

OWNER = "duenio-de-prueba"
ID_UNO = serie_id("uno")
REGISTRO = logging.getLogger("pruebas_evaca_ids")
REGISTRO.addHandler(logging.NullHandler())


def filas_del_texto(texto: str) -> list[list[str]]:
    """Celdas de las filas de datos de un Markdown con tabla."""
    celdas: list[list[str]] = []
    for linea in texto.splitlines():
        if not linea.startswith("|"):
            continue
        partes = [celda.strip() for celda in linea.strip("|").split("|")]
        if len(partes) < 3 or partes[0].lower() == "id":
            continue
        if set(partes[0]) <= {"-", ":", " "}:
            continue
        celdas.append(partes)
    return celdas


# ---------------------------------------------------------------------- #
# serie_id
# ---------------------------------------------------------------------- #
def test_el_id_se_calcula_con_la_formula_acordada() -> None:
    esperado = hashlib.sha256(b"evaca:usuario.ejemplo").hexdigest()[:9] + "-us"

    assert serie_id("Usuario.Ejemplo") == esperado


def test_el_id_es_estable_sin_espacios_ni_mayusculas() -> None:
    assert serie_id("  Usuario.Ejemplo  ") == serie_id("usuario.ejemplo")
    assert serie_id("uno") == serie_id("UNO")


def test_el_id_lleva_la_pista_de_dos_caracteres() -> None:
    assert serie_id("juan.perez").endswith("-ju")
    assert serie_id("AB.CD").endswith("-ab")  # minúsculas y sin puntos
    assert pista_id("ñandú") == "na"  # sin acentos
    assert pista_id("ana.b") == "an"  # fuera lo que no es letra o número


def test_la_pista_se_rellena_con_guiones_si_el_usuario_es_corto() -> None:
    assert pista_id("ab") == "ab"
    assert pista_id("a") == "-a"
    assert pista_id("") == "--"
    assert pista_id("·.·") == "--"  # ni una letra ni un número


def test_el_id_tiene_siempre_la_misma_forma() -> None:
    for usuario in ("uno", "juan.perez", "AB.CD", "ab", "a", ""):
        identificador = serie_id(usuario)
        assert len(identificador) == 12
        assert re.fullmatch(r"[0-9a-f]{9}-[a-z0-9-]{2}", identificador)


def test_el_id_no_lleva_el_nombre_completo() -> None:
    identificador = serie_id("un_nombre_larguisimo")

    assert "nombre" not in identificador
    assert identificador.endswith("-un")
    assert identificador != serie_id("otro_nombre")


def test_el_id_anterior_conserva_la_formula_de_12_hex() -> None:
    esperado = hashlib.sha256(b"evaca:usuario.ejemplo").hexdigest()[:12]

    assert serie_id_heredado("Usuario.Ejemplo") == esperado


# ---------------------------------------------------------------------- #
# La URL del feed
# ---------------------------------------------------------------------- #
def test_la_url_del_feed_usa_la_plantilla_y_el_id(monkeypatch) -> None:
    monkeypatch.delenv("EVACA_FEED_REPO", raising=False)
    monkeypatch.delenv("GITHUB_REPOSITORY", raising=False)
    url = serie_store.feed_url(ID_UNO, OWNER)

    assert url == (
        "https://raw.githubusercontent.com/"
        f"{OWNER}/eVaca-Centinela/main/data/prices/{ID_UNO}"
    )


def test_el_repositorio_del_feed_sale_del_entorno(monkeypatch) -> None:
    """4.4: si el repo se renombra, el feed no debe seguir apuntando al viejo."""
    monkeypatch.delenv("EVACA_FEED_REPO", raising=False)
    monkeypatch.setenv("GITHUB_REPOSITORY", "alguien/otro-repo")
    assert serie_store.feed_repo() == "otro-repo"

    monkeypatch.setenv("EVACA_FEED_REPO", "repo-explicito")
    assert serie_store.feed_repo() == "repo-explicito"


def test_la_url_del_feed_no_lleva_el_nombre_completo() -> None:
    url = serie_store.feed_url(serie_id("TraderSecreto"), OWNER)

    assert "tradersecreto" not in url.lower()
    assert url.endswith("-tr")  # solo la pista de 2 caracteres
    assert "watchlist" not in url


def test_el_duenio_sale_del_entorno_o_del_repositorio(monkeypatch) -> None:
    monkeypatch.delenv("EVACA_FEED_OWNER", raising=False)
    monkeypatch.setenv("GITHUB_REPOSITORY", "alguien/eVaca-Centinela")
    assert serie_store.feed_owner() == "alguien"

    monkeypatch.setenv("EVACA_FEED_OWNER", "otro-duenio")
    assert serie_store.feed_owner() == "otro-duenio"


# ---------------------------------------------------------------------- #
# El mapa: tres columnas y solo traders activos
# ---------------------------------------------------------------------- #
def test_el_mapa_tiene_tres_columnas() -> None:
    filas = [serie_store.IdRow(ID_UNO, "uno")]

    texto = serie_store.render_ids_map(filas, OWNER)
    celdas = filas_del_texto(texto)

    assert len(celdas) == 1
    assert celdas[0] == [ID_UNO, "uno", serie_store.feed_url(ID_UNO, OWNER)]


def test_el_mapa_elimina_las_filas_de_quien_ya_no_esta() -> None:
    id_viejo = serie_id("viejo")
    previas = [serie_store.IdRow(id_viejo, "viejo")]

    filas = serie_store.merge_ids(previas, ["uno"])

    assert [fila.id for fila in filas] == [ID_UNO]
    texto = serie_store.render_ids_map(filas, OWNER)
    assert "viejo" not in texto
    assert "uno" in texto


def test_si_alguien_vuelve_se_queda_una_sola_fila_activa() -> None:
    id_viejo = serie_id("viejo")
    previas = [serie_store.IdRow(id_viejo, "viejo", retirado=True)]

    filas = serie_store.merge_ids(previas, ["viejo"])

    assert len(filas) == 1
    assert filas[0].retirado is False


def test_las_personas_nuevas_se_anaden_al_final_y_sin_duplicados() -> None:
    previas = [serie_store.IdRow(ID_UNO, "uno")]

    filas = serie_store.merge_ids(previas, ["dos", "uno", "Dos"])

    assert [fila.usuario for fila in filas] == ["uno", "dos"]


def test_el_mapa_se_guarda_y_se_vuelve_a_leer(tmp_path: Path) -> None:
    ruta = tmp_path / serie_store.IDS_FILENAME
    filas = [
        serie_store.IdRow(ID_UNO, "uno"),
        serie_store.IdRow(serie_id("dos"), "dos"),
    ]

    assert serie_store.write_ids_map(ruta, filas, OWNER) is True
    assert serie_store.write_ids_map(ruta, filas, OWNER) is False  # sin cambios
    assert serie_store.load_ids_map(ruta) == filas


def test_al_borrar_un_trader_su_fila_desaparece_del_mapa(
    tmp_path: Path,
) -> None:
    ruta = tmp_path / serie_store.IDS_FILENAME
    borrado = serie_store.IdRow(serie_id("trader_borrado"), "trader_borrado")
    serie_store.write_ids_map(
        ruta, [serie_store.IdRow(ID_UNO, "uno"), borrado], OWNER
    )

    run = _run(tmp_path, usuarios=["uno"])

    assert run.run_ids(imprimir=False) == 0
    filas = serie_store.load_ids_map(ruta)
    assert [fila.id for fila in filas] == [ID_UNO]
    assert "trader_borrado" not in ruta.read_text(encoding="utf-8")


def test_sin_mapa_anterior_no_hay_filas(tmp_path: Path) -> None:
    assert serie_store.load_ids_map(tmp_path / "no-existe.md") == []
    assert serie_store.parse_ids_map("") == []
    assert serie_store.parse_ids_map("# solo comentarios\n") == []


def test_dos_usuarios_con_el_mismo_id_no_escriben_el_mapa(
    tmp_path: Path, monkeypatch
) -> None:
    """Un choque del hash fusionaría dos traders: mejor parar sin escribir."""
    monkeypatch.setattr(serie_run, "serie_id", lambda usuario: "000000000-xx")
    run = _run(tmp_path, usuarios=["uno", "dos"])

    assert run.run_ids(imprimir=False) == 1
    assert not (tmp_path / serie_store.IDS_FILENAME).exists()


# ---------------------------------------------------------------------- #
# --ids: no toca la red y no escribe donde no debe
# ---------------------------------------------------------------------- #
def _run(tmp_path: Path, **opciones) -> SerieRun:
    config = Config(
        users=opciones.pop("usuarios", ["uno"]),
        series=SeriesConfig(),
        users_source=tmp_path / "watchlist.md",
    )
    return SerieRun(
        config,
        RunConfig(ids_path=opciones.pop("ids_path", tmp_path / serie_store.IDS_FILENAME), **opciones),
        None,
        logger=REGISTRO,
    )


def test_ids_escribe_el_mapa_sin_pedir_nada(tmp_path: Path) -> None:
    run = _run(tmp_path)

    assert run.run_ids(imprimir=False) == 0

    filas = serie_store.load_ids_map(tmp_path / serie_store.IDS_FILENAME)
    assert [fila.id for fila in filas] == [ID_UNO]


def test_ids_no_escribe_en_dry_run(tmp_path: Path) -> None:
    run = _run(tmp_path, dry_run=True)

    assert run.run_ids(imprimir=False) == 0
    assert not (tmp_path / serie_store.IDS_FILENAME).exists()


def test_ids_sin_lista_no_escribe_el_mapa(tmp_path: Path) -> None:
    run = _run(tmp_path, usuarios=[])

    assert run.run_ids(imprimir=False) == 1
    assert not (tmp_path / serie_store.IDS_FILENAME).exists()


def test_el_mapa_no_se_escribe_dentro_del_repositorio_publico(tmp_path: Path) -> None:
    """El mapa lleva nombres: escribirlo en el repo público sería una fuga."""
    ruta = RAIZ_CODIGO / "_mapa_que_no_debe_crearse.md"
    assert not ruta.exists()
    run = _run(tmp_path, ids_path=ruta)
    try:
        assert run.run_ids(imprimir=False) == 1
    finally:
        assert not ruta.exists()


def test_en_github_actions_lee_la_variable(monkeypatch) -> None:
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    assert en_github_actions() is False

    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    assert en_github_actions() is True

    monkeypatch.setenv("GITHUB_ACTIONS", "false")
    assert en_github_actions() is False
