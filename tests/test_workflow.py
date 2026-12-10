"""Comprueba que los workflows de GitHub Actions están bien formados.

Un error de sintaxis en un workflow no se detecta hasta que GitHub intenta
ejecutarlo, y entonces el fallo es confuso (o, peor, el workflow simplemente
no se ejecuta y nadie se entera). Estos tests lo pillan antes de subir nada:

* el YAML se puede leer,
* cada bloque `run:` es shell válido,
* el aviso de fallo existe y está al final (es la red que evita que el
  monitor se quede mudo si falla una credencial),
* las claves SSH de GitHub están completas y bien formadas.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

yaml = pytest.importorskip("yaml")

RAIZ = Path(__file__).resolve().parents[1]
WORKFLOWS = sorted((RAIZ / ".github" / "workflows").glob("*.yml"))
ACCION_ESTADO = RAIZ / ".github" / "actions" / "preparar-estado" / "action.yml"
ACCION_AVISO = RAIZ / ".github" / "actions" / "avisar-fallo" / "action.yml"

# En Windows puede existir `bash.exe` (el lanzador de WSL) sin ninguna distro
# instalada: `shutil.which` lo encuentra, pero no ejecuta nada. Se prueba una
# vez de verdad y, si no funciona, estos tests se saltan.
_BASH_OK: bool | None = None


def _bash_funciona() -> bool:
    global _BASH_OK
    if _BASH_OK is None:
        if shutil.which("bash") is None:
            _BASH_OK = False
        else:
            try:
                _BASH_OK = (
                    subprocess.run(
                        ["bash", "-c", "exit 0"],
                        capture_output=True,
                        timeout=15,
                    ).returncode
                    == 0
                )
            except (OSError, subprocess.SubprocessError):
                _BASH_OK = False
    return _BASH_OK


def cargar(ruta: Path) -> dict:
    return yaml.safe_load(ruta.read_text(encoding="utf-8"))


def disparadores(doc: dict) -> dict:
    """En YAML, la clave `on:` se lee como el booleano True."""
    for clave in doc:
        if clave is True or clave == "on":
            return doc[clave] or {}
    return {}


def pasos(doc: dict) -> list[dict]:
    return list(doc["jobs"].values())[0]["steps"]


def texto_accion(ruta: Path) -> str:
    """Todo el shell de una acción compuesta, para comprobarlo igual."""
    doc = cargar(ruta)
    return "\n".join(paso.get("run", "") for paso in doc["runs"]["steps"])


# ---------------------------------------------------------------------- #
# Formato general
# ---------------------------------------------------------------------- #
def test_hay_workflows():
    assert WORKFLOWS, "no encuentro ningún workflow en .github/workflows"


@pytest.mark.parametrize("ruta", WORKFLOWS, ids=lambda p: p.name)
def test_el_yaml_se_puede_leer(ruta):
    doc = cargar(ruta)
    assert doc.get("name"), f"{ruta.name} no tiene 'name'"
    assert "jobs" in doc, f"{ruta.name} no tiene 'jobs'"


@pytest.mark.parametrize("ruta", WORKFLOWS, ids=lambda p: p.name)
def test_cada_paso_es_shell_valido(ruta, tmp_path):
    if not _bash_funciona():  # pragma: no cover
        pytest.skip("bash no disponible o sin distro WSL")
    for indice, paso in enumerate(pasos(cargar(ruta))):
        if "run" not in paso:
            continue
        # El fichero se escribe DENTRO del proyecto (no en /tmp): en Windows
        # /tmp no existe y el test fallaba por el sitio donde se guardaba el
        # guion, no por el guion. Ver `_ruta_para_bash`.
        # Los saltos van en LF a propósito: con CRLF, bash se atraganta con
        # las funciones y los heredoc del workflow.
        archivo = tmp_path / "_paso_del_workflow.sh"
        archivo.write_text(paso["run"], encoding="utf-8", newline="\n")
        resultado = subprocess.run(
            ["bash", "-n", _ruta_para_bash(archivo)], capture_output=True, text=True
        )
        assert resultado.returncode == 0, (
            f"{ruta.name}, paso «{paso.get('name', indice)}»: "
            f"el shell no es válido:\n{resultado.stderr}"
        )


def _ruta_para_bash(archivo: Path) -> str:
    """Traduce una ruta de Windows a la que entiende el bash que haya.

    En Linux y macOS la ruta vale tal cual. En Windows, el `bash` que suele
    estar disponible es el de WSL (`C:\\Windows\\System32\\bash.exe`, que es un
    lanzador de unos 200 KB) o el de Git. Ninguno entiende `D:\\...`: hay que
    pasarla como `/mnt/d/...` (WSL) o `D:/...` (Git Bash).
    """
    texto = str(archivo)
    if os.name != "nt":
        return texto
    unix = texto.replace("\\", "/")
    if _es_lanzador_de_wsl():
        return "/mnt/" + unix[0].lower() + unix[2:]
    return unix


def _es_lanzador_de_wsl() -> bool:
    """¿El `bash` del PATH es el lanzador de WSL?

    No sirve mirar dentro del propio Windows (por ejemplo `/proc/version`):
    eso existe dentro de Linux, no aquí. El lanzador de WSL se distingue por
    ser un ejecutable grande (unos 86 KB, frente a los ~50 KB del `bash.exe`
    de Git).
    """
    ruta = shutil.which("bash")
    if not ruta:
        return False
    try:
        return Path(ruta).stat().st_size > 70_000
    except OSError:  # pragma: no cover
        return False


@pytest.mark.parametrize("ruta", WORKFLOWS, ids=lambda p: p.name)
def test_los_pasos_tienen_nombre(ruta):
    for paso in pasos(cargar(ruta)):
        assert paso.get("name"), f"hay un paso sin 'name' en {ruta.name}"
        assert "uses" in paso or "run" in paso, (
            f"el paso «{paso.get('name')}» de {ruta.name} no hace nada"
        )


# ---------------------------------------------------------------------- #
# El workflow del monitor
# ---------------------------------------------------------------------- #
@pytest.fixture(scope="module")
def monitor() -> dict:
    doc = cargar(RAIZ / ".github" / "workflows" / "monitorTelegram.yml")
    return doc


def test_el_monitor_no_se_dispara_solo(monitor):
    """No debe tener 'schedule': lo lanza cron-job.org desde fuera."""
    assert "schedule" not in disparadores(monitor), (
        "el workflow tiene un cron propio; se decidió que lo dispare "
        "cron-job.org para no depender de los minutos de GitHub"
    )
    assert "workflow_dispatch" in disparadores(monitor)


def test_avisa_si_algo_falla(monitor):
    """La red de seguridad.

    Sin un paso que avise cuando algo falla, un problema de credenciales
    dejaría el monitor mudo: el paso de revisar carteras no llegaría a
    ejecutarse y lo único visible sería una ❌ en la pestaña Actions.
    """
    avisos = [
        paso
        for paso in pasos(monitor)
        if str(paso.get("if", "")).strip() == "failure()"
    ]
    assert avisos, "no hay ningún paso con 'if: failure()' que avise del fallo"
    # Y debe ir al final, para que el estado se intente guardar antes.
    assert pasos(monitor)[-1] in avisos, (
        "el aviso de fallo debe ser el último paso"
    )


def test_el_aviso_de_fallo_manda_a_telegram(monitor):
    aviso = [
        p for p in pasos(monitor) if str(p.get("if", "")).strip() == "failure()"
    ][0]
    assert str(aviso.get("uses", "")).endswith("avisar-fallo"), (
        "el aviso de fallo debería usar la acción compuesta común"
    )
    accion = cargar(ACCION_AVISO)
    assert "token" in accion["inputs"]
    assert "chat_id" in accion["inputs"]
    texto = texto_accion(ACCION_AVISO)
    assert "api.telegram.org" in texto
    assert "TOKEN" in texto and "CHAT_ID" in texto
    # Si no puede avisar, no debe tumbar el job con un error distinto.
    assert "|| echo" in texto


def test_el_estado_se_guarda_pase_lo_que_pase(monitor):
    guardar = [p for p in pasos(monitor) if p.get("if") == "always()"]
    assert guardar, "el paso de guardar el estado debe tener 'if: always()'"


def test_el_clon_es_superficial_y_de_la_rama_correcta(monitor):
    """`--depth 1` a secas perdería el estado, y en silencio.

    Sin `--branch`, git solo trae la rama por defecto del remoto. Si el
    repositorio de estado se creó con 'master' (o su HEAD apunta ahí) y el
    estado vive en 'main', el clon sale VACÍO. El monitor creería entonces
    que es la primera vez en cada ejecución y repetiría avisos sin parar.

    Con `--depth 1 --branch <rama>` el clon trae justo la rama del estado.
    """
    preparar = texto_accion(ACCION_ESTADO)

    assert "--depth 1" in preparar, "el clon no es superficial: baja todo el historial"
    assert '--branch "$STATE_BRANCH"' in preparar, (
        "el clon superficial no indica la rama: si el HEAD del remoto no es la "
        "del estado, el clon quedaría vacío y se perdería el estado"
    )
    # Y debe haber salida para el repositorio recién creado (sin esa rama).
    assert "init --quiet" in preparar, "no hay salida para un repositorio vacío"


def test_el_historial_se_compacta(monitor):
    """El repositorio de estado no debe acumular histórico.

    El monitor solo lee el estado actual: los commits anteriores no sirven
    para nada y son un registro fechado de las operaciones de terceros.
    """
    guardar = [p for p in pasos(monitor) if p.get("name") == "Guardar el estado"][0]
    run = guardar["run"]

    assert "--orphan" in run, "no se está compactando el historial"
    assert "--force-with-lease" in run, (
        "la compactación necesita reemplazar la rama remota, pero sin pisar "
        "lo que haya entrado entre el fetch y el push"
    )
    # La compactación debe incluir TODOS los ficheros de estado, no solo uno:
    # si se dejara fuera cooldown.json se perderían las marcas de avisos.
    assert "git add -A" in run


def test_la_compactacion_se_puede_desactivar(monitor):
    """Debe existir una salida de emergencia.

    Compactar deja el repositorio sin posibilidad de deshacer un cambio. Si
    alguien prefiere conservar algo de historial, tiene que poder hacerlo sin
    editar el cuerpo del workflow.
    """
    assert "COMPACTAR_HISTORIAL" in monitor["jobs"]["monitor"].get("env", {}), (
        "falta la variable que permite desactivar la compactación"
    )
    guardar = [p for p in pasos(monitor) if p.get("name") == "Guardar el estado"][0]
    assert 'if [ "$COMPACTAR_HISTORIAL" = "true" ]' in guardar["run"]


def test_soporta_repositorio_de_estado_privado(monitor):
    """El estado puede vivir fuera, para poder tener el código público."""
    preparar = [
        p
        for p in pasos(monitor)
        if str(p.get("uses", "")).endswith("preparar-estado")
    ]
    assert preparar, "no hay ningún paso que use la acción de estado"
    assert "state_repo" in (preparar[0].get("with") or {}), (
        "la acción no recibe el repositorio de estado"
    )
    texto = texto_accion(ACCION_ESTADO)
    assert ".state-repo" in texto
    assert "EVACA_STATE" in "".join(
        str(p.get("env", {})) for p in pasos(monitor)
    )


def test_acepta_deploy_key_y_token(monitor):
    """Las dos formas de identificarse deben estar soportadas."""
    accion = cargar(ACCION_ESTADO)
    assert "deploy_key" in accion["inputs"], "falta soporte de deploy key"
    assert "repo_token" in accion["inputs"], "falta soporte de token"
    # La deploy key tiene prioridad (no caduca y no se puede sobre-otorgar).
    texto = texto_accion(ACCION_ESTADO)
    assert "CREDENCIAL=deploy_key" in texto
    assert "CREDENCIAL=token" in texto
    assert texto.index("CREDENCIAL=deploy_key") < texto.index("CREDENCIAL=token")


def test_no_cae_al_modo_local_si_la_credencial_falla(monitor):
    """Configurar el estado a medias no puede acabar escribiendo en este repo.

    Antes, si STATE_REPO estaba puesto pero la credencial no, el workflow
    avisaba con un warning y seguia en modo local: guardaba el estado real (a
    quien sigues y sus carteras) en el repositorio publico. Ahora se para.
    """
    preparar = texto_accion(ACCION_ESTADO)

    # Antes de clonar se comprueba el acceso, y si no esta, se sale.
    assert "git ls-remote" in preparar
    assert "No puedo acceder a" in preparar
    assert "::error::" in preparar

    # Si el repositorio tiene la rama pero el clon falla, tampoco se empieza
    # de cero (eso mandaria lineas base y repetiria avisos).
    assert "no he podido clonarla" in preparar
    assert "empiezo de cero" in preparar  # solo para el caso "rama no existe"
    assert preparar.index("no he podido clonarla") < preparar.index("empiezo de cero")


def test_el_clon_de_la_deploy_key_verifica_el_host(monitor):
    """Con StrictHostKeyChecking=yes, el known_hosts debe ser el correcto."""
    preparar = texto_accion(ACCION_ESTADO)
    assert "StrictHostKeyChecking=yes" in preparar
    assert "IdentitiesOnly=yes" in preparar
    # Claves de GitHub fijadas a mano, en vez de ssh-keyscan (que es TOFU).
    # Se miran solo las líneas de código: el comentario que lo explica sí
    # puede nombrarlo.
    codigo = [
        linea for linea in preparar.splitlines() if not linea.strip().startswith("#")
    ]
    assert not any("ssh-keyscan" in linea for linea in codigo), (
        "se está usando ssh-keyscan, que acepta la clave del servidor sin "
        "comprobarla la primera vez"
    )
    assert "github.com ssh-ed25519 " in preparar
    # Permisos: ssh se niega a usar una clave legible por otros.
    assert "chmod 600 ~/.ssh/state_key" in preparar


def test_el_clon_le_dice_a_git_que_use_la_clave(monitor):
    """Regresión de un fallo que se escapó una vez.

    `git` NO usa la clave de la deploy key por su cuenta: busca las de
    siempre (~/.ssh/id_ed25519, id_rsa...). Si no se le indica, el clon falla
    con 'Permission denied (publickey)' aunque la deploy key esté bien puesta
    en GitHub. Hay que pasarle la clave explícitamente.
    """
    preparar = texto_accion(ACCION_ESTADO)

    # La clave debe pasarse a git para el clon inicial...
    assert "GIT_SSH_COMMAND" in preparar, (
        "el clon no recibe la clave: fallará con Permission denied"
    )
    # ...y quedar configurada en el repositorio clonado para el push.
    assert "core.sshCommand" in preparar, (
        "el push posterior no sabe qué clave usar"
    )


def test_la_identidad_del_commit_se_configura_dentro_del_repo_de_estado(monitor):
    """Regresión: el commit se hace en OTRO repositorio.

    Si `git config user.email` se ejecuta fuera de .state-repo, el commit
    falla con "Author identity unknown", porque cada repositorio tiene su
    propia configuración.
    """
    guardar = [p for p in pasos(monitor) if p.get("name") == "Guardar el estado"][0]
    run = guardar["run"]

    # La línea del cd...
    indice_cd = run.index("cd .state-repo")
    # ...debe ir ANTES de configurar la identidad del modo remoto.
    assert run.index("git config user.name") > indice_cd, (
        "la identidad se configura antes de entrar en .state-repo: el commit "
        "fallaría con 'Author identity unknown'"
    )
    # Y el modo local también tiene que configurarla.
    assert run.count("git config user.name") >= 2, (
        "falta configurar la identidad en el modo local"
    )


def test_las_claves_de_github_estan_bien_formadas(monitor):
    """Un solo carácter mal y fallaría la verificación del host.

    El contenido se compara con lo que publica GitHub en
    https://api.github.com/meta (sin necesidad de red aquí: se comprueba que
    son dos claves completas y de los tipos esperados).
    """
    preparar = texto_accion(ACCION_ESTADO)
    claves = [
        linea.strip()
        for linea in preparar.splitlines()
        if linea.strip().startswith("github.com ")
    ]
    assert len(claves) == 2, f"esperaba 2 claves de GitHub, hay {len(claves)}"
    tipos = {clave.split()[1] for clave in claves}
    assert tipos == {"ssh-ed25519", "ecdsa-sha2-nistp256"}
    for clave in claves:
        material = clave.split()[2]
        assert len(material) > 60, f"clave sospechosamente corta: {clave[:40]}"
        assert " " not in material


# ---------------------------------------------------------------------- #
# La lista de personas vive en el repositorio de estado (privado)
# ---------------------------------------------------------------------- #
def _paso_revisar(monitor: dict) -> dict:
    return [
        p
        for p in pasos(monitor)
        if p.get("name") == "Revisar carteras y avisar por Telegram"
    ][0]


def test_la_lista_se_lee_del_repositorio_de_estado(monitor):
    """La lista no puede estar en este repositorio, que es público.

    Se lee de `.state-repo/watchlist.md`, el repositorio de estado (privado)
    que el paso anterior clona. En este repositorio no hay lista ni plantilla.
    """
    assert _paso_revisar(monitor)["env"]["EVACA_WATCHLIST_MD"] == (
        ".state-repo/watchlist.md"
    )


def test_el_workflow_no_usa_el_secreto_evaca_users(monitor):
    """Si el workflow pasara `EVACA_USERS`, el fichero se ignoraría en silencio.

    Ese secreto tiene prioridad sobre `watchlist.md` (ver `config.py`), así que
    volver a enchufarlo dejaría la lista del repositorio de estado sin efecto.
    Y como los secretos son de solo escritura, nadie vería por qué sus cambios
    no hacen nada hasta perder un buen rato. Se revisan TODOS los workflows,
    no solo el del monitor.
    """
    for ruta in WORKFLOWS:
        doc = cargar(ruta)
        for nombre, job in doc["jobs"].items():
            assert "EVACA_USERS" not in (job.get("env") or {}), (
                f"{ruta.name}, job {nombre}: pasa EVACA_USERS"
            )
            for paso in job["steps"]:
                assert "EVACA_USERS" not in (paso.get("env") or {}), (
                    f"{ruta.name}, paso «{paso.get('name')}»: pasa EVACA_USERS"
                )


def test_la_falta_de_lista_se_explica_bien(monitor):
    """Sin lista, el error del monitor despista.

    Diría «No hay ningún usuario que seguir. Escribe uno por línea en
    watchlist.md», que manda a mirar el fichero público, donde precisamente no
    hay que escribir nada. El fallo real casi siempre es el clon del
    repositorio de estado o su credencial.
    """
    run = _paso_revisar(monitor)["run"]
    assert "::error::" in run, "el fallo no se marca como error del workflow"
    assert "repositorio de estado" in run, "el mensaje no dice dónde está la lista"
    assert "exit 1" in run, "el paso seguiría adelante sin lista"


def test_los_nombres_se_enmascaran_en_el_log(monitor):
    """El log de este repositorio es público: no puede llevar los nombres.

    Se enmascaran con el MISMO parser que usa el monitor, para que la cadena
    enmascarada sea exactamente la que se imprime después. Con las líneas en
    crudo, una viñeta o una URL dejarían el nombre a la vista.
    """
    run = _paso_revisar(monitor)["run"]
    assert "::add-mask::" in run, "los nombres van al log sin enmascarar"
    assert "load_usernames" in run, (
        "se enmascaran las líneas del fichero tal cual, no los usuarios que "
        "saca el parser: una viñeta o una URL esquivarían el enmascarado"
    )


def test_el_push_no_revierte_una_edicion_de_la_lista(monitor):
    """El push --force reemplaza la rama entera del repositorio de estado.

    Si has editado watchlist.md en GitHub mientras la ejecución estaba en
    marcha, el clon no se ha enterado y la compactación del historial
    revertiría tu cambio sin decir nada. Por eso se refresca del remoto justo
    antes de fotografiar el estado. Lo mismo vale para Mapas.md, que lo
    escribe el workflow de las series: si los dos coinciden, el monitor puede
    borrar la fila nueva del mapa.
    """
    guardar = [p for p in pasos(monitor) if p.get("name") == "Guardar el estado"][0]
    run = guardar["run"]

    # La rama se refresca antes de preparar el commit...
    indice_fetch = run.index("git fetch --quiet --depth 1")
    indice_add = run.index("git add -A")
    assert indice_fetch < indice_add, (
        "la lista se refresca después de preparar el commit: el push "
        "revertiría la edición"
    )
    assert "watchlist.md" in run[indice_fetch:indice_add]
    assert "Mapas.md" in run[indice_fetch:indice_add], (
        "el mapa privado no se refresca antes de compactar: la fila nueva que "
        "acaba de escribir el workflow de las series se perdería"
    )
    # ...y el push no pisa lo que haya entrado entre el fetch y el envío.
    assert "--force-with-lease" in run


# ---------------------------------------------------------------------- #
# Los demás workflows de diagnóstico
# ---------------------------------------------------------------------- #
def test_el_workflow_de_telegram_tiene_su_comando():
    doc = cargar(RAIZ / ".github" / "workflows" / "test-telegram.yml")
    texto = "\n".join(p.get("run", "") for p in pasos(doc))
    assert "notify-test" in texto


def test_los_workflows_de_diagnostico_usan_ping_y_resolve():
    doc = cargar(RAIZ / ".github" / "workflows" / "test-evaca.yml")
    texto = "\n".join(p.get("run", "") for p in pasos(doc))
    assert "ping" in texto and "resolve" in texto


def test_el_checkout_no_persiste_credenciales(monitor):
    """`actions/checkout` guarda su token en la configuración de git.

    Ese token solo vale para ESTE repositorio. Con token HTTPS, git lo usa por
    delante de la credencial del estado y GitHub responde "Repository not
    found" al clonar el repositorio privado: fue el fallo real del primer
    intento con token. Con deploy key no pasaba porque va por SSH.
    """
    checkout = [
        p
        for p in pasos(monitor)
        if str(p.get("uses", "")).startswith("actions/checkout")
    ][0]
    assert checkout.get("with", {}).get("persist-credentials") is False


def test_las_credenciales_del_estado_sobreviven_al_checkout(monitor):
    """Sin credenciales persistidas, cada modo pone la suya."""
    preparar = texto_accion(ACCION_ESTADO)
    # Token: cabecera en la config del clon, para el push y el fetch previo.
    assert "extraheader" in preparar

    guardar = [p for p in pasos(monitor) if p.get("name") == "Guardar el estado"][0]
    # Modo local: token del workflow en la URL del remoto.
    assert "x-access-token:${GITHUB_TOKEN}" in guardar["run"]
    assert "GITHUB_TOKEN" in (guardar.get("env") or {})


def test_el_diagnostico_avisa_si_falta_la_lista():
    """El diagnóstico debe distinguir «falta la lista» de «credencial rota».

    Son los dos fallos que se parecen, y el mensaje del monitor manda a mirar
    el fichero público en los dos casos.
    """
    doc = cargar(RAIZ / ".github" / "workflows" / "diagnostico-estado.yml")
    texto = "\n".join(p.get("run", "") for p in pasos(doc))
    assert "watchlist.md" in texto


def test_el_diagnostico_acepta_token_y_deploy_key():
    """El diagnóstico tiene que servir con la credencial que uses.

    Si solo mira STATE_DEPLOY_KEY, quien use token ve un error rojo que no es
    su problema (y pierde el diagnóstico justo cuando lo necesita).
    """
    doc = cargar(RAIZ / ".github" / "workflows" / "diagnostico-estado.yml")
    pasos_diag = pasos(doc)
    texto = "\n".join(p.get("run", "") for p in pasos_diag)

    assert "credencial" in texto, "no distingue con qué credencial trabaja"
    assert "STATE_REPO_TOKEN" in texto
    assert "STATE_DEPLOY_KEY" in texto
    # El token se comprueba también contra la API (permiso de escritura real).
    assert "api.github.com/repos/" in texto
    assert "Contents: Read and write" in texto


# ---------------------------------------------------------------------- #
# Reglas comunes a todos los workflows
# ---------------------------------------------------------------------- #
@pytest.mark.parametrize("ruta", WORKFLOWS, ids=lambda p: p.name)
def test_todos_los_workflows_declaran_permisos(ruta):
    """Un workflow con secretos no puede quedarse con los permisos por defecto."""
    doc = cargar(ruta)
    assert "permissions" in doc, f"{ruta.name} no declara 'permissions'"


@pytest.mark.parametrize("ruta", WORKFLOWS, ids=lambda p: p.name)
def test_las_acciones_externas_estan_fijadas(ruta):
    """Una etiqueta como `@v4` se puede mover; un SHA, no."""
    patron = re.compile(r"^[^@\s]+@[0-9a-f]{40}$")
    doc = cargar(ruta)
    for nombre, job in doc["jobs"].items():
        for paso in job["steps"]:
            uses = str(paso.get("uses", "")).strip()
            if not uses or uses.startswith("./") or uses.startswith("docker://"):
                continue
            assert patron.match(uses), (
                f"{ruta.name}, job {nombre}, paso «{paso.get('name')}»: "
                f"la acción {uses} no está fijada por SHA"
            )


@pytest.mark.parametrize("ruta", WORKFLOWS, ids=lambda p: p.name)
def test_los_inputs_no_se_interpolan_en_run(ruta):
    """`${{ inputs.* }}` dentro de `run` permite inyección de shell."""
    doc = cargar(ruta)
    for job in doc["jobs"].values():
        for paso in job["steps"]:
            run = paso.get("run") or ""
            assert "${{ inputs." not in run, (
                f"{ruta.name}, paso «{paso.get('name')}»: un input se "
                f"interpola dentro del shell"
            )


def test_el_dispatch_normal_no_fuerza_el_horario(monitor):
    """cron-job.org también dispara `workflow_dispatch`: no puede forzar."""
    run = _paso_revisar(monitor)["run"]
    assert "github.event_name" not in run, (
        "se usa el tipo de evento para forzar: las pasadas automáticas se "
        "saltarían el horario de watchlist.yml"
    )
    assert 'if [ "$FORZAR" = "true" ]' in run
    assert "forzar" in disparadores(monitor)["workflow_dispatch"]["inputs"]


def test_los_dos_monitores_comparten_la_cola_del_estado(monitor):
    """Sin una cola común, dos pasadas pueden duplicar avisos o pisarse."""
    pp = cargar(RAIZ / ".github" / "workflows" / "monitorPP.yml")
    assert monitor.get("concurrency", {}).get("group") == "eVaca-estado"
    assert pp.get("concurrency", {}).get("group") == "eVaca-estado"


def test_las_acciones_compuestas_existen():
    assert ACCION_ESTADO.is_file(), "falta .github/actions/preparar-estado"
    assert ACCION_AVISO.is_file(), "falta .github/actions/avisar-fallo"


def test_monitor_pp_tambien_avisa_si_falla():
    """Un fallo de las series no puede quedarse solo en la pestaña Actions."""
    pp = cargar(RAIZ / ".github" / "workflows" / "monitorPP.yml")
    avisos = [
        p for p in pasos(pp) if str(p.get("if", "")).strip() == "failure()"
    ]
    assert avisos, "monitorPP no tiene red de seguridad"
    assert str(avisos[-1].get("uses", "")).endswith("avisar-fallo")
